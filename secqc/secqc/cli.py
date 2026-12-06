"""Command line.

  secqc preprocess <ticket_dir> [-o OUT] [--workers N]      deterministic tier only -> evidence.json
  secqc run <ticket_dir> [-o OUT] [--sort-to DIR]           one ticket, on-disk checks -> result.json (+ sorted)
  secqc batch <root_dir> -o OUT [--sort-to DIR [--sort-mode copy|move]]
        every ticket folder under root, on-disk checks, sorted into pass/fail/referral
  (run and batch use on-disk checks only unless --endpoint URL --model NAME or --mock is given)
  secqc bench-photos <ticket_dir>... [--repeat K] [--workers N] [--avg-photos X]
  secqc bench-model <evidence.json> [--endpoint URL --model NAME | --mock] [--tickets N]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import tempfile
import time
from pathlib import Path

from .config import DEFAULT, Config


def _cfg(args) -> Config:
    cfg = Config()
    if getattr(args, "endpoint", None):
        cfg.model.base_url = args.endpoint
    if getattr(args, "model", None):
        cfg.model.model = args.model
    if getattr(args, "api_key", None):
        cfg.model.api_key = args.api_key
    if getattr(args, "structured", None):
        cfg.model.structured_output = args.structured
    if getattr(args, "timeout", None):
        cfg.model.timeout_s = args.timeout
    if getattr(args, "max_tokens", None):
        cfg.model.max_tokens = args.max_tokens
    if getattr(args, "image_budget", None):
        cfg.model.image_token_budget = args.image_budget
    if getattr(args, "strict_missing", False):
        cfg.questions.strict_missing = True
    if getattr(args, "require_manifest", False):
        cfg.photo.require_manifest = True
    return cfg


def _backend(args, cfg: Config, disk_ok: bool = False):
    """A real endpoint, an explicitly requested mock, or (disk_ok) None = on-disk checks only, no model.
    Never a silent fallback to the mock."""
    from .llm import MockBackend, OpenAIBackend
    if args.mock and args.endpoint:
        raise SystemExit("Give either --endpoint (real model) or --mock (simulated run), not both.")
    if not args.mock and not args.endpoint and disk_ok:
        return None
    if args.mock:
        lat = args.mock_latency if args.mock_latency is not None else (12.0 if args.cmd == "bench-model" else 0.0)
        return MockBackend(latency_s=(lat, lat / 3), capacity=args.mock_capacity)
    if args.endpoint:
        return OpenAIBackend(cfg.model)
    raise SystemExit("No model given. Use --endpoint URL --model NAME for a real review, or --mock for a "
                     "simulated run (simulated results are never final).")


def cmd_preprocess(args):
    from .pipeline import preprocess
    ev = preprocess(args.ticket_dir, args.out, _cfg(args), args.workers)
    _print_summary(ev)


def cmd_run(args):
    from .pipeline import run_ticket
    cfg = _cfg(args)
    backend = _backend(args, cfg, disk_ok=True)

    async def go():
        try:
            return await run_ticket(args.ticket_dir, backend, args.out, cfg, args.workers, args.sort_to,
                                    args.sort_mode)
        finally:
            if backend is not None:
                await backend.close()
    ev = asyncio.run(go())
    _print_summary(ev)
    if ev.get("sorted_to"):
        print("Sorted to", ev["sorted_to"])


def cmd_batch(args):
    """Every ticket folder under root, end to end: on-disk checks (default), or with a model when
    --endpoint or --mock is given; result.json per ticket, and sorting with --sort-to."""
    from .pipeline import run_many
    root = Path(args.root)
    sort_root = Path(args.sort_to).resolve() if args.sort_to else None
    out_root = Path(args.out).resolve()
    dirs = [d for d in sorted(root.iterdir()) if d.is_dir() and any(d.glob("*.json"))
            and d.resolve() not in (sort_root, out_root)]
    cfg = _cfg(args)
    backend = _backend(args, cfg, disk_ok=True)
    counts: dict[str, int] = {}
    if backend is None:
        print("On-disk checks only (no model). Answers that need a look at the photos are accepted as "
              "recorded and listed in each summary.\n")

    def done(ev):
        if ev.get("failed"):
            print(f"{ev.get('folder')}: FAILED {ev['failed']}")
            counts["failed"] = counts.get("failed", 0) + 1
            return
        r = ev["report"]
        where = Path(ev["sorted_to"]).parent.relative_to(sort_root).as_posix() if ev.get("sorted_to") else ""
        key = where or r["outcome"]
        counts[key] = counts.get(key, 0) + 1
        print(f"{ev['task_id']:>10}  {r['outcome']:24} {r['result_status']:11} "
              f"legacy={r['legacy']['decision']:7} {('-> ' + where) if where else ''}")

    async def go():
        try:
            return await run_many(dirs, backend, args.out, cfg, args.workers, args.sort_to, args.sort_mode,
                                  on_done=done)
        finally:
            if backend is not None:
                await backend.close()
    t = time.perf_counter()
    asyncio.run(go())
    print(f"\n{len(dirs)} tickets in {time.perf_counter() - t:.1f}s: "
          + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


def cmd_bench_photos(args):
    from .pipeline import preprocess_many
    dirs = [Path(d) for d in args.ticket_dirs] * args.repeat
    workers = args.workers or os.cpu_count() or 1
    t = time.perf_counter()
    evs = preprocess_many(dirs, args.out, _cfg(args), workers)
    dt = time.perf_counter() - t
    photos = [p for e in evs for p in e["photos"]]
    n = len(photos)
    rate = n / dt
    per = {k: statistics.mean(p["timings_s"].get(k, 0) for p in photos) for k in photos[0]["timings_s"]}
    need = 40000 * args.avg_photos / 86400
    print(json.dumps({
        "workers": workers, "cpu_count": os.cpu_count(), "photos": n, "seconds": round(dt, 2),
        "photos_per_s": round(rate, 2), "photos_per_s_per_worker": round(rate / workers, 3),
        "mean_step_seconds": {k: round(v, 3) for k, v in per.items()},
        "ocr_engine": photos[0].get("ocr_engine"), "photo_size": f"{photos[0]['width']}x{photos[0]['height']}",
        "target_40k_per_day": {"avg_photos": args.avg_photos, "photos_per_s_needed": round(need, 2),
                               "workers_needed_at_this_speed": round(need / (rate / workers), 1),
                               "with_1.5x_headroom": round(1.5 * need / (rate / workers), 1)},
    }, indent=1))


def cmd_bench_model(args):
    from .judgment import SCHEMA, build_messages
    cfg = _cfg(args)
    backend = _backend(args, cfg)
    ev = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    msgs = build_messages(ev, cfg.model)

    async def one(i, lat, errs):
        t = time.perf_counter()
        try:
            await backend.complete(msgs, SCHEMA)
            lat.append(time.perf_counter() - t)
        except Exception as e:   # noqa: BLE001
            errs.append(str(e))

    async def go():
        lat, errs = [], []
        t = time.perf_counter()
        await asyncio.gather(*(one(i, lat, errs) for i in range(args.tickets)))
        dt = time.perf_counter() - t
        await backend.close()
        return lat, errs, dt

    lat, errs, dt = asyncio.run(go())
    lat.sort()
    p = lambda q: round(lat[min(len(lat) - 1, int(q * len(lat)))], 2) if lat else None   # noqa: E731
    per_min = len(lat) / dt * 60
    print(json.dumps({
        "backend": type(backend).__name__, "tickets": args.tickets, "ok": len(lat), "errors": len(errs),
        "seconds": round(dt, 1), "tickets_per_min": round(per_min, 1), "tickets_per_day": int(per_min * 1440),
        "queue_plus_service_p50_s": p(0.5), "queue_plus_service_p95_s": p(0.95),
        "service_p95_s": round(backend.limiter.p95(), 2),
        "concurrency_found": backend.limiter.limit, "concurrency_steps": [c for _, c in backend.limiter.history][-12:],
        "usage": backend.usage, "meets_40k_per_day": per_min * 1440 >= 40000,
        "photos_per_call": sum(1 for x in msgs[1]["content"] if x.get("type") == "image_url"),
        "image_tokens_est_per_call": ev.get("model_request", {}).get("image_tokens_est"),
        "completion_tokens_per_call": round(backend.usage["completion_tokens"] / max(1, backend.usage["calls"])),
    }, indent=1, default=str))


def _print_summary(ev: dict):
    d, r = ev["decision"], ev["report"]
    print(f"Task {ev['task_id']}: {r['outcome'].upper()}  final={r['outcome_final']}"
          f"  (legacy: {d['decision']} {d['decision_rule']})")
    print(r["outcome_summary"])
    if r.get("pending_checks"):
        print("Waiting for the photo review:", ", ".join(r["pending_checks"]))
    for g in r.get("approval_gates", []):
        state = g.get("status") or ("pending" if g["passed"] is None else "pass" if g["passed"] else "fail")
        print(f" - gate {g['gate']}: {state.replace('_', ' ').upper() if state == 'fail' else state.replace('_', ' ')}"
              + (f" ({g['detail']})" if g["detail"] else ""))
    for o in r["observation_not_reported_by_tech"]:
        print(" - observation:", o["observation"])
    for a in r["actions_for_contractor"]:
        print(" - action:", a)
    print("Result status:", ev["report"].get("result_status", "evidence only (no result.json until the model step)"))
    print("Timings:", ev.get("timings"))
    print("Evidence written to", ev.get("out_dir", ""))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="secqc", description="SEC meter ticket checks")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def model_args(p):
        p.add_argument("--endpoint", help="OpenAI-compatible base URL, e.g. http://gpu:8000/v1")
        p.add_argument("--model", help="model name served at the endpoint")
        p.add_argument("--api-key", default=None)
        p.add_argument("--structured", choices=["json_schema", "structured_outputs", "guided_json", "none"],
                       default=None, help="how the schema is sent (default json_schema)")
        p.add_argument("--timeout", type=float, default=None, help="seconds per model call (default 150)")
        p.add_argument("--max-tokens", type=int, default=None, help="answer token cap (default 4096)")
        p.add_argument("--image-budget", type=int, default=None,
                       help="image tokens per call; every distinct photo is resized to fit (default 36000)")
        p.add_argument("--mock", action="store_true", help="use the mock model (no GPU needed)")
        # No delay for run and batch (functional tests); bench-model sets a realistic one for capacity tests.
        p.add_argument("--mock-latency", type=float, default=None,
                       help="seconds the mock waits per call (default 0 for run/batch, 12 for bench-model)")
        p.add_argument("--mock-capacity", type=int, default=16)

    p = sub.add_parser("preprocess")
    p.add_argument("ticket_dir")
    p.add_argument("-o", "--out")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--strict-missing", action="store_true", help="every master-list question is required")
    p.add_argument("--require-manifest", action="store_true", help="a ticket without a photo list is incomplete")
    p.set_defaults(fn=cmd_preprocess)

    def sort_args(p):
        p.add_argument("--sort-to", default=None,
                       help="put each ticket into DIR/pass, fail, referral or retry (mock runs: DIR/simulated/...)")
        p.add_argument("--sort-mode", choices=["copy", "move"], default=None,
                       help="copy (default) keeps the original ticket folder; move moves it")

    p = sub.add_parser("run")
    p.add_argument("ticket_dir")
    p.add_argument("-o", "--out")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--strict-missing", action="store_true")
    p.add_argument("--require-manifest", action="store_true")
    model_args(p)
    sort_args(p)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("batch")
    p.add_argument("root")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--strict-missing", action="store_true")
    p.add_argument("--require-manifest", action="store_true")
    model_args(p)
    sort_args(p)
    p.set_defaults(fn=cmd_batch)

    p = sub.add_parser("bench-photos")
    p.add_argument("ticket_dirs", nargs="+")
    p.add_argument("--repeat", type=int, default=5)
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--avg-photos", type=float, default=20)
    p.add_argument("-o", "--out", default=os.path.join(tempfile.gettempdir(), "secqc_bench"))
    p.set_defaults(fn=cmd_bench_photos)

    p = sub.add_parser("bench-model")
    p.add_argument("evidence")
    p.add_argument("--tickets", type=int, default=100)
    model_args(p)
    p.set_defaults(fn=cmd_bench_model)

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
