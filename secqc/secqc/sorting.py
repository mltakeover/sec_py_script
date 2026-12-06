"""Sort each checked ticket into a pass, fail, referral or retry folder.

    <sort_root>/pass/<ticket>/         approve
    <sort_root>/fail/<ticket>/         return for correction
    <sort_root>/referral/<ticket>/     request more evidence, hold for suspected hazard, human review
    <sort_root>/retry/<ticket>/        not final: the photo review failed or did not run; run it again
    <sort_root>/simulated/<folder>/<ticket>/   any run with the mock model (never a real result)
    <sort_root>/sort_log.csv           one line per sorting, for shadow comparison

Each sorted ticket folder holds the ticket's own files (input JSON and photos), result.json and a short
summary.txt. A ticket is only ever in one folder: sorting it again removes its earlier placement.

Mode "copy" (default) leaves the original ticket folder where it is, which suits shadow mode alongside
SEC's existing process. Mode "move" moves the ticket folder itself.
"""
from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .config import DEFAULT, Config

LOG_NAME = "sort_log.csv"
_LOG_FIELDS = ["time_utc", "task_id", "ticket", "folder", "outcome", "result_status", "outcome_reasons",
               "legacy_decision", "legacy_rule", "error"]


def folder_for(report: dict, cfg: Config = DEFAULT) -> str:
    """Relative destination folder for a result: 'pass', 'fail', 'referral', 'retry', or 'simulated/...'."""
    sc = cfg.sorting
    status = report.get("result_status")
    outcome = report.get("outcome", "pending")
    if status == "simulated":
        inner = sc.folders.get(outcome, sc.retry_folder) if not report.get("error") else sc.retry_folder
        return f"{sc.simulated_folder}/{inner}"
    if status != "final":
        return sc.retry_folder
    return sc.folders.get(outcome, sc.retry_folder)


def _all_folders(cfg: Config) -> list[str]:
    sc = cfg.sorting
    inner = sorted(set(sc.folders.values()) | {sc.retry_folder})
    return inner + [f"{sc.simulated_folder}/{x}" for x in inner]


def summary_text(report: dict, folder: str) -> str:
    lines = [f"Task {report.get('task_id', '')} ({report.get('task_type', '')})",
             f"Folder: {folder}",
             f"Outcome: {report.get('outcome', '').replace('_', ' ').upper()}   "
             f"(result status: {report.get('result_status', '')})",
             "", report.get("outcome_summary", ""), ""]
    unchecked = [q["question"] for q in report.get("question_results", []) if q.get("result") == "not_checked"]
    if unchecked:
        lines += ["Not checked by code (accepted as recorded; needs a look at the photos):"] + \
                 [f" - {x}" for x in unchecked] + [""]
    if report.get("specialist_referrals"):
        lines += ["Specialist referral (suspected hazard):"] + [f" - {x}" for x in report["specialist_referrals"]] + [""]
    if report.get("actions_for_contractor"):
        lines += ["Actions for the contractor:"] + [f" - {x}" for x in report["actions_for_contractor"]] + [""]
    gates = report.get("approval_gates") or []
    if gates:
        lines.append("Approval gates:")
        for g in gates:
            state = (g.get("status") or ("pending" if g["passed"] is None else "pass" if g["passed"] else "fail"))
            state = "FAIL" if state == "fail" else state.replace("_", " ")
            lines.append(f" - {g['gate']}: {state}" + (f" ({g['detail']})" if g.get("detail") else ""))
        lines.append("")
    leg = report.get("legacy") or {}
    if leg:
        lines.append(f"Legacy decision (v0.3 rules, for comparison): {leg.get('decision')} {leg.get('decision_rule')}")
    if report.get("error"):
        lines.append(f"Error: {report['error']}")
    return "\n".join(lines) + "\n"


def sort_ticket(ticket_dir: str | Path, report: dict, sort_root: str | Path, mode: str = "copy",
                out_dir: str | Path | None = None, cfg: Config = DEFAULT) -> Path:
    """Place the ticket in its folder under sort_root and return the destination path."""
    if mode not in ("copy", "move"):
        raise ValueError(f"sort mode must be 'copy' or 'move', not {mode!r}")
    src = Path(ticket_dir).resolve()
    root = Path(sort_root).resolve()
    folder = folder_for(report, cfg)
    dest = root / folder / src.name
    if _inside(src, root):
        mode = "move"            # re-run of a ticket already sorted (e.g. from retry/): it moves, never doubles
    out = Path(out_dir).resolve() if out_dir else None

    # A ticket is in one folder only: remove earlier placements made by this tool (never the source itself).
    for f in _all_folders(cfg):
        old = root / f / src.name
        if old.exists() and old != src and not _inside(src, old):
            shutil.rmtree(old)

    if dest == src:
        pass                                              # already in the right folder
    elif mode == "copy":
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            if out is not None and (item.resolve() == out or _inside(out, item.resolve())):
                continue                                  # the tool's own output folder stays where it is
            if item.name == "_secqc":
                continue
            target = dest / item.name
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            else:
                shutil.copy2(item, target)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.move(str(src), str(dest))

    (dest / "result.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    (dest / "summary.txt").write_text(summary_text(report, folder), encoding="utf-8")
    _log(root, report, src.name, folder)
    return dest


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _log(root: Path, report: dict, ticket: str, folder: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / LOG_NAME
    new = not path.exists()
    leg = report.get("legacy") or {}
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=_LOG_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"time_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    "task_id": report.get("task_id", ""), "ticket": ticket, "folder": folder,
                    "outcome": report.get("outcome", ""), "result_status": report.get("result_status", ""),
                    "outcome_reasons": " ".join(report.get("outcome_reasons", [])),
                    "legacy_decision": leg.get("decision", ""), "legacy_rule": leg.get("decision_rule", ""),
                    "error": report.get("error", "")})
