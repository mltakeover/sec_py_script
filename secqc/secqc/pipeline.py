"""Run the deterministic tier for one ticket or many, then (optionally) the model."""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import __version__
from .catalogue import definition_for
from .checks import run_checks
from .config import DEFAULT, Config
from .decision import decide
from .outcome import evaluate
from .photo import process_photo
from .questions import settle_questions
from .report import build_report
from .ticket import Ticket, load_ticket


def _init_worker():
    os.environ.setdefault("SECQC_OCR_THREADS", "1")


def _workers(cfg: Config) -> int:
    return cfg.workers or os.cpu_count() or 1


def process_photos(jobs: list[tuple[str, str]], cfg: Config = DEFAULT, workers: int | None = None) -> list[dict]:
    """jobs = [(photo_path, out_dir)]. Photos, not tickets, are the unit of parallel work."""
    n = workers if workers is not None else _workers(cfg)
    if n <= 1 or len(jobs) <= 1:
        return [process_photo(p, o, cfg) for p, o in jobs]
    # macOS and Windows start workers with "spawn"; SECQC_MP_START=spawn reproduces that on Linux.
    import multiprocessing as mp
    ctx = mp.get_context(os.environ.get("SECQC_MP_START") or None)
    with ProcessPoolExecutor(max_workers=n, initializer=_init_worker, mp_context=ctx) as ex:
        return list(ex.map(process_photo, [p for p, _ in jobs], [o for _, o in jobs], [cfg] * len(jobs)))


def _verifications(checks: dict) -> list[dict]:
    """Reject-level leads that rest on one OCR reading: the model must read them before any reject."""
    out = []
    t = checks["task"]
    if t["status"] == "FAIL" and not t.get("verified"):
        out.append({"vid": "task_id", "status": "pending", "claim": t["reason"], "photos": t.get("photos", []),
                    "task": "Read the Task Id printed in the watermark box of this photo, digit by digit. "
                            "Report exactly the digits you see, or 'unreadable'."})
    rd = checks.get("reading", {})
    if rd.get("status") == "FAIL" and rd.get("photos"):
        out.append({"vid": "meter_reading", "status": "pending",
                    "claim": f"entered {rd.get('entered')}, display read as {rd.get('display')}",
                    "photos": rd["photos"],
                    "task": "Read the kWh reading on the meter display in this photo, digit by digit. "
                            "Report exactly the digits before any decimal point, or 'unreadable'."})
    return out


def assemble(ticket: Ticket, photos: list[dict], out_dir: Path, cfg: Config = DEFAULT, timings: dict | None = None) -> dict:
    t = time.perf_counter()
    checks = run_checks(ticket, photos, cfg)
    definition = definition_for(ticket.ifs.task_type, ticket.ifs.category)
    qresults = settle_questions(ticket, checks, cfg, definition)
    verifications = _verifications(checks)
    ev = {
        "version": __version__,
        "rules": rules_version(),
        "task_id": ticket.ifs.task_id,
        "folder": str(ticket.folder),
        "out_dir": str(out_dir),
        "ifs": ticket.ifs.to_dict(),
        "manifest": ticket.manifest.to_dict(),
        "survey_definition": {k: definition.get(k) for k in ("key", "approved", "source", "required", "required_extras",
                                                             "required_components")},
        "survey": {
            "answers": {k: {"key": ticket.survey.source_keys.get(k, ""), "raw": a.raw, "english": a.english(),
                            "kind": a.kind, "needs_translation": a.needs_translation}
                        for k, a in ticket.survey.answers.items()},
            "extras": ticket.survey.extras,
            "unmapped": ticket.survey.unmapped,
        },
        "photos": photos,
        "checks": checks,
        "verifications": verifications,
    }
    decision = decide(ticket, checks, qresults, None, photos, cfg, definition, verifications)
    ev["questions"] = [r.to_dict() for r in qresults]
    ev["decision"] = decision
    ev["for_model"] = [{"qid": r.qid, "question": r.question, "task": r.model_task, "provisional": r.provisional}
                       for r in qresults if r.result == "pending"]
    ev["framework"] = evaluate(ev, qresults, None, decision, ticket, cfg, definition, model_done=False)
    ev["report"] = build_report(ev, qresults, decision)
    timings = dict(timings or {})
    timings["checks_and_rules_s"] = round(time.perf_counter() - t, 4)
    ev["timings"] = timings
    out_dir.mkdir(parents=True, exist_ok=True)
    # Ingest publishes the evidence record only. result.json is written once the model step has run
    # (or was not needed), and always states whether it is final.
    (out_dir / "evidence.json").write_text(json.dumps(ev, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    return ev


def preprocess(ticket_dir: str | Path, out_dir: str | Path | None = None, cfg: Config = DEFAULT,
               workers: int | None = None) -> dict:
    t0 = time.perf_counter()
    ticket = load_ticket(ticket_dir)
    out = Path(out_dir) if out_dir else Path(ticket_dir) / "_secqc"
    t1 = time.perf_counter()
    photos = process_photos([(str(p.path), str(out)) for p in ticket.photos], cfg, workers)
    t2 = time.perf_counter()
    return assemble(ticket, photos, out, cfg, {"load_s": round(t1 - t0, 4), "photos_s": round(t2 - t1, 4),
                                               "photos": len(photos)})


def preprocess_many(ticket_dirs: list[str | Path], out_root: str | Path, cfg: Config = DEFAULT,
                    workers: int | None = None, name_by: str = "task_id") -> list[dict]:
    """Batch mode: every photo of every ticket goes into one worker pool.

    Output folder per ticket: out_root/<task ID> (name_by="task_id"), or out_root/<ticket folder name>
    (name_by="folder", used by run_many so that two submissions of one task never share an output folder).
    Two different folders with the same task ID in one call also fall back to the folder name."""
    tickets = [load_ticket(d) for d in ticket_dirs]
    folders_per_id: dict[str, set] = {}
    for tk in tickets:
        folders_per_id.setdefault(tk.ifs.task_id, set()).add(str(Path(tk.folder).resolve()))
    names = [tk.folder.name if (name_by == "folder" or not tk.ifs.task_id
                                or len(folders_per_id[tk.ifs.task_id]) > 1) else tk.ifs.task_id
             for tk in tickets]
    jobs, owner = [], []
    for i, tk in enumerate(tickets):
        out = Path(out_root) / names[i]
        for p in tk.photos:
            jobs.append((str(p.path), str(out)))
            owner.append(i)
    t = time.perf_counter()
    results = process_photos(jobs, cfg, workers)
    elapsed = time.perf_counter() - t
    per_ticket: dict[int, list[dict]] = {i: [] for i in range(len(tickets))}
    for i, r in zip(owner, results):
        per_ticket[i].append(r)
    evs = []
    for i, tk in enumerate(tickets):
        out = Path(out_root) / names[i]
        evs.append(assemble(tk, per_ticket[i], out, cfg, {"batch_photos_s": round(elapsed, 3)}))
    return evs


# --------------------------------------------------------------------------- with the model

def rules_version() -> dict:
    from .judgment import PROMPT_ID, PROMPT_VERSION
    return {"package": __version__, "prompt": PROMPT_ID, "prompt_version": PROMPT_VERSION,
            "framework": "SEC AI-Based Quality Assurance for Meter Tasks (Meter_Maintenance_Phase_2_1_1), "
                         "proposed design, subject to technical approval"}


def finish(ev: dict, ticket: Ticket, ans: dict, cfg: Config = DEFAULT, error: str = "",
           backend_info: dict | None = None, disk: bool = False) -> dict:
    """Merge the model's answers (or, with disk=True, settle everything on disk), re-run the legacy decision
    table and the framework outcome, rebuild the report."""
    from .judgment import merge, needs_model
    from .questions import QResult, settle_on_disk
    qresults = [QResult(**q) for q in ev["questions"]]
    model = {k: v for k, v in (ans or {}).items() if not k.startswith("_") or k == "_validation_errors"}
    if disk:
        model, error = {}, ""
        qresults = settle_on_disk(qresults, ticket, ev["checks"])
        _settle_disk_checks(ev)
        backend_info = {"name": "none", "model": "", "simulated": False, "called": False, "mode": "disk"}
    elif model and not error:
        qresults, model = merge(ev, qresults, model, ticket)
    definition = definition_for(ticket.ifs.task_type, ticket.ifs.category)
    decision = decide(ticket, ev["checks"], qresults, model if not error else {}, ev["photos"], cfg, definition,
                      ev.get("verifications"))
    backend_info = backend_info or ev.get("backend") or {}
    if backend_info.get("simulated"):
        decision["decision_final"] = False
        decision["simulated"] = True
    model_done = disk or (bool(model) and not error) or (not error and not needs_model(ev))
    ev["mode"] = "disk" if disk else "model"
    ev["framework"] = evaluate(ev, qresults, model if model_done else {}, decision, ticket, cfg, definition,
                               model_done=model_done, error=error, disk=disk)
    ev["backend"] = backend_info
    ev["model_answer"] = ans
    ev["questions"] = [r.to_dict() for r in qresults]
    ev["decision"] = decision
    ev["report"] = build_report(ev, qresults, decision, model if not error else {}, error=error,
                                backend=backend_info)
    return ev


def _settle_disk_checks(ev: dict) -> None:
    """On disk nothing is left for the model: open verifications stay unconfirmed (one OCR reading), and a
    replacement whose serials code read in time order is accepted with its position in the box not checked."""
    for v in ev.get("verifications", []):
        if v.get("status") == "pending":
            v.update({"status": "done", "outcome": "not_confirmed_on_disk"})
    rep = ev["checks"]["meter"]["replacement"]
    if rep.get("status") == "pending_position_check":
        rep.update({"status": "confirmed_on_disk", "shown": True,
                    "reason": "the old meter and the new meter are read in separate photos in time order; "
                              "whether the new one sits in the old one's place is not checked by code"})


async def complete_ticket(ev: dict, ticket_dir: str | Path, backend, out_dir: str | Path, cfg: Config = DEFAULT,
                          sort_to: str | Path | None = None, sort_mode: str | None = None,
                          started: float | None = None) -> dict:
    """Finish one pre-processed ticket: the model step (or on-disk checks only when backend is None), the
    outcome, result.json, then sorting."""
    from .judgment import judge, needs_model
    t1 = time.perf_counter()
    ans, error = {}, ""
    if backend is None:
        ticket = load_ticket(ticket_dir)
        ev = finish(ev, ticket, {}, cfg, disk=True)
    elif needs_model(ev):
        try:
            ans = await judge(ev, backend, cfg.model)
        except Exception as e:   # noqa: BLE001 - the result must still be written, marked provisional
            error = f"model step failed: {type(e).__name__}: {e}"
    t2 = time.perf_counter()
    if backend is not None:
        ticket = load_ticket(ticket_dir)
        info = {"name": type(backend).__name__, "simulated": bool(getattr(backend, "simulated", True)),
                "model": "" if getattr(backend, "simulated", True) else cfg.model.model,
                "called": bool(ans) or bool(error)}
        ev = finish(ev, ticket, ans, cfg, error, info)
        ev["timings"].update({"model_s": round(t2 - t1, 3)})
    if started is not None:
        ev["timings"]["total_s"] = round(time.perf_counter() - started, 3)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "evidence.json").write_text(json.dumps(ev, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    (out / "result.json").write_text(json.dumps(ev["report"], indent=1, ensure_ascii=False), encoding="utf-8")
    if sort_to:
        from .sorting import sort_ticket
        dest = sort_ticket(ticket_dir, ev["report"], sort_to, sort_mode or cfg.sorting.mode, out, cfg)
        ev["sorted_to"] = str(dest)
    return ev


async def run_ticket(ticket_dir: str | Path, backend, out_dir: str | Path | None = None, cfg: Config = DEFAULT,
                     workers: int | None = None, sort_to: str | Path | None = None,
                     sort_mode: str | None = None) -> dict:
    t0 = time.perf_counter()
    out = Path(out_dir) if out_dir else Path(ticket_dir) / "_secqc"
    ev = preprocess(ticket_dir, out, cfg, workers)
    ev["timings"]["deterministic_s"] = round(time.perf_counter() - t0, 3)
    return await complete_ticket(ev, ticket_dir, backend, out, cfg, sort_to, sort_mode, started=t0)


async def run_many(ticket_dirs: list[str | Path], backend, out_root: str | Path, cfg: Config = DEFAULT,
                   workers: int | None = None, sort_to: str | Path | None = None, sort_mode: str | None = None,
                   chunk: int = 50, on_done=None) -> list[dict]:
    """Many tickets end to end. Photos are processed chunk by chunk in the worker pool while the model calls
    for earlier chunks run (the backend's adaptive limiter sets how many run at once). A ticket that fails
    to load or process is reported and skipped; it never stops the batch."""
    import asyncio
    loop = asyncio.get_running_loop()
    dirs = [Path(d) for d in ticket_dirs]
    tasks: list = []
    failed: list[dict] = []

    async def one(ev):
        t_dir = Path(ev["folder"])
        try:
            res = await complete_ticket(ev, t_dir, backend, ev["out_dir"], cfg, sort_to, sort_mode)
        except Exception as e:   # noqa: BLE001
            res = {"task_id": ev.get("task_id"), "folder": str(t_dir), "failed": f"{type(e).__name__}: {e}"}
        if on_done:
            on_done(res)
        return res

    for i in range(0, len(dirs), max(1, chunk)):
        part = dirs[i:i + chunk]
        try:
            evs = await loop.run_in_executor(None, preprocess_many, part, out_root, cfg, workers, "folder")
        except Exception:   # noqa: BLE001 - fall back to one ticket at a time to isolate the bad one
            evs = []
            for d in part:
                try:
                    evs += await loop.run_in_executor(None, preprocess_many, [d], out_root, cfg, workers, "folder")
                except Exception as e:   # noqa: BLE001
                    rec = {"task_id": "", "folder": str(d), "failed": f"{type(e).__name__}: {e}"}
                    failed.append(rec)
                    if on_done:
                        on_done(rec)
        tasks += [asyncio.ensure_future(one(ev)) for ev in evs]
    return failed + list(await asyncio.gather(*tasks))
