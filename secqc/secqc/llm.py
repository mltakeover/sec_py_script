"""Model access: OpenAI-compatible endpoint (vLLM, SGLang, Ollama, ...) with adaptive concurrency,
plus a mock backend so the pipeline and the capacity test run without any GPU."""
from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import time
from collections import deque
from pathlib import Path

from .config import ModelConfig


class ModelError(Exception):
    def __init__(self, msg: str, retryable: bool):
        super().__init__(msg)
        self.retryable = retryable


class AdaptiveLimiter:
    """AIMD concurrency: +1 slot after a window of fast successes, halve on timeout/429/5xx.

    Finds what the endpoint can take without being told its hardware.
    """

    def __init__(self, start: int, lo: int, hi: int, target_s: float):
        self.limit, self.lo, self.hi, self.target = start, lo, hi, target_s
        self.in_flight = 0
        self._cond = asyncio.Condition()
        self._ok_since_change = 0
        self.latencies: deque[float] = deque(maxlen=200)
        self.history: list[tuple[float, int]] = [(time.time(), start)]

    async def acquire(self):
        async with self._cond:
            while self.in_flight >= self.limit:
                await self._cond.wait()
            self.in_flight += 1

    async def release(self, latency: float | None, overloaded: bool):
        async with self._cond:
            self.in_flight -= 1
            if overloaded:
                self.limit = max(self.lo, self.limit // 2)
                self._ok_since_change = 0
                self.history.append((time.time(), self.limit))
            elif latency is not None:
                self.latencies.append(latency)
                self._ok_since_change += 1
                if latency <= self.target and self._ok_since_change >= self.limit and self.limit < self.hi:
                    self.limit += 1
                    self._ok_since_change = 0
                    self.history.append((time.time(), self.limit))
                elif latency > self.target * 1.5 and self.limit > self.lo:
                    self.limit -= 1
                    self._ok_since_change = 0
                    self.history.append((time.time(), self.limit))
            self._cond.notify_all()

    def p95(self) -> float:
        if not self.latencies:
            return 0.0
        s = sorted(self.latencies)
        return s[min(len(s) - 1, int(0.95 * len(s)))]


def image_part(path: str | Path) -> dict:
    data = base64.b64encode(Path(path).read_bytes()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}}


def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


class OpenAIBackend:
    simulated = False

    def __init__(self, cfg: ModelConfig):
        import httpx
        self.cfg = cfg
        self.limiter = AdaptiveLimiter(cfg.start_concurrency, cfg.min_concurrency, cfg.max_concurrency, cfg.target_p95_s)
        self.client = httpx.AsyncClient(base_url=cfg.base_url.rstrip("/"), timeout=cfg.timeout_s,
                                        headers={"Authorization": f"Bearer {cfg.api_key}"})
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0, "errors": 0}

    async def complete(self, messages: list[dict], schema: dict | None = None) -> dict:
        body = {"model": self.cfg.model, "messages": messages, "max_tokens": self.cfg.max_tokens,
                "temperature": self.cfg.temperature}
        for k in ("top_p", "top_k", "presence_penalty", "seed"):
            if getattr(self.cfg, k, None) is not None:
                body[k] = getattr(self.cfg, k)
        if schema and self.cfg.structured_output == "json_schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "review", "schema": schema, "strict": True}}
        elif schema and self.cfg.structured_output == "structured_outputs":
            body["structured_outputs"] = {"json": schema}          # vLLM 0.12 and later
        elif schema and self.cfg.structured_output == "guided_json":
            body["guided_json"] = schema                            # vLLM before 0.12 (removed in 0.12)
        last = None
        for attempt in range(self.cfg.retries + 1):
            await self.limiter.acquire()
            t = time.perf_counter()
            overloaded, latency = False, None
            try:
                r = await self.client.post("/chat/completions", json=body)
                if r.status_code == 429 or r.status_code >= 500:
                    overloaded = True
                    raise ModelError(f"HTTP {r.status_code}", retryable=True)
                if r.status_code >= 400:
                    raise ModelError(f"HTTP {r.status_code}: {r.text[:300]}", retryable=False)
                data = r.json()
                latency = time.perf_counter() - t
                u = data.get("usage") or {}
                self.usage["prompt_tokens"] += u.get("prompt_tokens", 0)
                self.usage["completion_tokens"] += u.get("completion_tokens", 0)
                self.usage["calls"] += 1
                choice = data["choices"][0]
                if choice.get("finish_reason") == "length":
                    raise ModelError(f"answer cut off at max_tokens={self.cfg.max_tokens}; raise max_tokens",
                                     retryable=False)
                content = choice["message"]["content"]
                out = _extract_json(content)
                out["_latency_s"] = round(latency, 2)
                out["_usage"] = u
                return out
            except ModelError as e:
                last = e
                self.usage["errors"] += 1
                if not e.retryable:
                    raise
            except json.JSONDecodeError as e:
                last = ModelError(f"model did not return JSON: {e}", retryable=True)
                self.usage["errors"] += 1
            except Exception as e:   # noqa: BLE001 - timeouts and connection errors
                overloaded = True
                last = ModelError(f"{type(e).__name__}: {e}", retryable=True)
                self.usage["errors"] += 1
            finally:
                await self.limiter.release(latency, overloaded)
            await asyncio.sleep(min(2 ** attempt, 8) * (0.5 + random.random()))
        raise last or ModelError("unknown error", retryable=False)

    async def close(self):
        await self.client.aclose()


class MockBackend:
    simulated = True   # every result produced with this backend is marked simulated and can never be final
    """Answers every pending question with 'pass' after a simulated delay.

    latency_s: (mean, jitter). capacity: max requests served at full speed in parallel;
    above it the latency grows, and above 2x capacity it returns 429 - like a real server.
    """

    def __init__(self, latency_s=(12.0, 4.0), capacity: int = 16, start_concurrency: int = 4):
        self.mean, self.jitter, self.capacity = latency_s[0], latency_s[1], capacity
        self.active = 0
        self.limiter = AdaptiveLimiter(start_concurrency, 1, 256, target_s=latency_s[0] * 1.6)
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0, "errors": 0}

    async def complete(self, messages: list[dict], schema: dict | None = None) -> dict:
        for attempt in range(4):
            await self.limiter.acquire()
            self.active += 1
            t = time.perf_counter()
            overloaded, latency = False, None
            try:
                if self.active > 2 * self.capacity:
                    overloaded = True
                    self.usage["errors"] += 1
                    continue
                slow = max(1.0, self.active / self.capacity)
                if self.mean > 0:
                    await asyncio.sleep(max(0.05, random.gauss(self.mean, self.jitter / 2)) * slow)
                latency = time.perf_counter() - t
                self.usage["calls"] += 1
                n_img = sum(1 for m in messages for p in (m["content"] if isinstance(m["content"], list) else [])
                            if p.get("type") == "image_url")
                self.usage["prompt_tokens"] += 4000 + 1200 * n_img
                self.usage["completion_tokens"] += 1800
                return self._answer(messages) | {"_latency_s": round(latency, 2)}
            finally:
                self.active -= 1
                await self.limiter.release(latency, overloaded)
            await asyncio.sleep(0.2 * (attempt + 1))
        raise ModelError("mock overloaded", retryable=True)

    def _answer(self, messages) -> dict:
        """A well-formed v2 answer in which everything is shown and consistent. Simulated, never final."""
        text = " ".join(p.get("text", "") for m in messages
                        for p in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}]))
        qids = re.findall(r"\[qid:([a-z_]+)\]", text)
        files = re.findall(r"Photo (P\d+)\b", text) or re.findall(r"Photo \d+: (\S+)", text)
        img = files[0] if files else ""
        comps = ["meter_box", "meter", "circuit_breaker", "utility_terminals", "customer_terminals",
                 "utility_cables", "customer_cables", "earthing", "seals", "warning_labels", "current_transformers"]
        views = ["exterior_overall", "interior_overall", "meter_clear", "breaker_clear", "utility_terminals_closeup",
                 "customer_terminals_closeup", "cable_routes", "before_after_pairs"]
        return {
            "equipment_present": True,
            "evidence_views": [{"view": v, "covered": "clear", "images": [img] if img else []} for v in views],
            "components": [{"component": c, "coverage": "clear", "side_basis": "cable_routing",
                            "images": [img] if img else [], "limits": "", "na_reason": ""} for c in comps],
            "connections": [{"ref": r, "kind": "terminal", "side": side, "where": "mock terminal", "image": img,
                             "bbox_2d": [], "state": "no_visible_defect", "cables_at_terminal": 1}
                            for r, side in (("U1", "utility"), ("C1", "customer"))],
            "observations": [],
            "questions": [{"qid": q, "result": "consistent", "fail_kind": "", "image": img, "bbox_2d": [],
                           "evidence": "Mock: shown as the contractor said."} for q in qids],
            "meter_labels": [], "other_meter_unread": False, "meter_displays": 1, "plates": [], "breaker_amps": [],
            "box_material": "cannot be checked", "box_material_sign": "", "phase_order_wrong": False,
            "tightening": {"torque_wrench_visible": False, "reading_visible": False, "linked_to_terminal": False,
                           "image": ""},
            "replacement_position": {"old_image": "", "new_image": "", "same_position": "", "evidence": ""},
            "verifications": [], "translations": [],
        }

    async def close(self):
        pass
