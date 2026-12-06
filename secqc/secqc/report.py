"""Plain-English report built from templates (no model needed): result.json, schema secqc-result/2.

The ticket outcome and its findings follow SEC's proposed AI-Based Quality Assurance framework (outcome.py):
one record per finding with the original answer, component, photo and place in it, comparison result,
observation with visibility limits and confidence, risk and follow-up, and an empty reviewer decision.
The v1 decision (approve/reject/refer from the D1-D21 table) is kept under "legacy" for shadow comparison.
"""
from __future__ import annotations

from datetime import date

SCHEMA_VERSION = "secqc-result/2"

_LEAD = {"approve": "Approved because", "reject": "Rejected because", "refer": "Needs human review because"}
_OUTCOME_LEAD = {
    "approve": "Eligible for approval: every required component is documented, the answers are consistent with "
               "the photos and no unresolved defect is visible",
    "return_for_correction": "Return for correction because",
    "request_more_evidence": "Request more evidence because",
    "hold_suspected_hazard": "Hold quality approval (suspected hazard) because",
    "human_review": "Needs human review because",
    "pending": "Not decided yet because the photo review has not completed;",
}
_OUTCOME_WORD = {"return_for_correction": "to return", "request_more_evidence": "needing more evidence",
                 "hold_suspected_hazard": "suspected hazard", "human_review": "for human review", "flag": "flagged"}


def nice_date(iso: str) -> str:
    try:
        d = date.fromisoformat(iso[:10])
        return f"{d.day} {d.strftime('%B')} {d.year}"
    except (ValueError, TypeError):
        return iso or ""


def _q(qresults, qid):
    return next((r for r in qresults if r.qid == qid), None)


def _lc(s: str) -> str:
    s = s.strip().rstrip(".")
    return s[:1].lower() + s[1:] if s and not s[:2].isupper() else s


def _reason(rule: str, ev: dict, qresults, model: dict) -> str:
    c = ev["checks"]
    m = c["meter"]
    fails = lambda cls: [r for r in qresults if r.result == "fail" and r.fail_class == cls]   # noqa: E731
    loc = c["location"]
    if rule == "FOREIGN_PHOTOS":
        f = c["membership"]["foreign_by_watermark"][0]
        n = len(c["membership"]["foreign_by_watermark"])
        return (f"{n} photo{'s' if n > 1 else ''} in this ticket carr{'y' if n > 1 else 'ies'} the watermark of another "
                f"task (for example task {f['watermark_task']}), so the photo set may be mixed")
    if rule == "INPUT_INCOMPLETE":
        return "the photo set for this ticket is incomplete: " + decision_detail(ev, rule)
    if rule == "D2U":
        t = c["task"]
        return (f"one photo watermark shows task {t.get('watermark_task')}, not the IFS task {ev['ifs']['task_id']}, "
                f"but this reading is not confirmed")
    if rule == "D3U":
        return (f"the meter label read ({m.get('physical_meter')}) is not the IFS meter ({m['ifs_meter']}), "
                f"but the reading is not confirmed by a second source")
    if rule == "MODEL_EVIDENCE_INVALID":
        return "the photo review returned evidence that could not be validated against the supplied photos"
    if rule in ("D5U", "D6U"):
        cls = "unverified_reject_plate" if rule == "D5U" else "unverified_reject_breaker"
        r = fails(cls)
        return _lc(r[0].evidence) if r else "a mismatch could not be confirmed"
    if rule == "D20U":
        return (f"the photo location is {loc.get('distance_m')} metres from the task location in IFS, but the photo "
                f"GPS is not confirmed by a second photo")
    if rule == "DEFINITION_NOT_APPROVED":
        return (f"every check passed, but the survey for {ev.get('survey_definition', {}).get('key', 'this task type')} "
                f"tickets is not yet confirmed by SEC, so the ticket cannot be approved automatically")
    if rule == "D1":
        return "there is no meter or electrical equipment in the photos"
    if rule == "D1B":
        return (f"there is no electrical equipment in the photos and the photo location is {loc.get('distance_m')} "
                f"metres from the task location in IFS")
    if rule == "D1C":
        return (f"the photo location matches the task location in IFS ({loc.get('distance_m')} metres), although no "
                f"electrical equipment shows in the photos")
    if rule == "D2":
        return (f"the photos are from another task: the watermark shows task {c['task'].get('watermark_task')}, "
                f"but IFS has task {ev['ifs']['task_id']}")
    if rule == "D3":
        return f"the meter in the photo is not the IFS meter: the photo shows {m['physical_meter']}, but IFS has {m['ifs_meter']}"
    if rule in ("D5", "D6", "D7", "D7B", "D10", "D12", "D16"):
        cls = {"D5": "reject_plate", "D6": "reject_breaker", "D7": "reject_unreachable",
               "D7B": "contradicted_unreachable", "D10": "contradicted", "D12": "cannot_check", "D16": "refer_plate"}[rule]
        r = fails(cls)
        return _lc(r[0].evidence) if r else rule
    if rule == "D8":
        return "the photos show the cables in the wrong phase order"
    if rule == "D9":
        sf = (model.get("safety_findings") or [{}])[0]
        return "the photos show a safety problem: " + _lc(sf.get("finding", "see the photos"))
    if rule == "D11":
        n = len([r for r in qresults if r.fail_class == "unanswered" and r.severity == "red"])
        return f"the contractor did not answer {n} required questions"
    if rule == "D13":
        return "the meter could not be confirmed: " + _lc(m["reason"])
    if rule == "D14":
        return "no photo has a readable watermark, so the task, date and place cannot be checked"
    if rule == "D15":
        days = ", ".join(nice_date(d) for d in c["date"].get("photo_days", []))
        return f"the photos were taken on {days}, but the IFS work day is {nice_date(c['date']['ifs_work_day'])}"
    if rule == "D17":
        r = [x for x in qresults if x.result == "fail" and x.severity == "red"
             and x.fail_class in ("other", "unanswered", "meter_unconfirmed", "not_applicable")]
        return _lc(r[0].evidence) if r else "a required check failed"
    if rule == "D18":
        r = [x for x in qresults if x.qid.startswith("sticker_") and x.result == "fail"]
        return "the warning sticker check failed on this sticker task: " + (_lc(r[0].evidence) if r else "")
    if rule == "D20":
        return f"the photo location is {loc.get('distance_m')} metres from the task location in IFS"
    if rule == "D21":
        return f"the photo location is {loc.get('distance_m')} metres from the task location in IFS, so a person must check the site"
    if rule == "D19":
        return "every required check passed"
    return "the checks are not complete"


def decision_detail(ev: dict, rule: str) -> str:
    return (ev.get("decision", {}).get("rule_details") or {}).get(rule, "")


def _identity_sentence(ev: dict, qresults) -> str:
    c = ev["checks"]
    m, b, s = c["meter"], c["breaker"], c["subscription"]
    parts = []
    if m["status"] == "APPROVED":
        parts.append(f"The meter number ({m['physical_meter']}) matches IFS")
    elif m.get("physical_meter"):
        parts.append(f"The photo shows meter {m['physical_meter']}, but IFS has {m['ifs_meter']}")
    else:
        parts.append(f"The meter label could not be read; IFS has meter {m['ifs_meter']}")
    q9 = _q(qresults, "subscription_match")
    if s.get("result") == "match":
        parts.append(f"the subscription number on the box ({s['plates'][0]['plate']}) matches IFS")
    elif q9 is not None and q9.result == "fail":
        parts.append("the subscription number could not be confirmed")
    elif q9 is not None and q9.result == "pending":
        parts.append("the subscription plate is still being checked")
    if ev["ifs"].get("breaker_capacity") is not None:
        if b.get("result") == "match":
            parts.append(f"the breaker rating ({b['amps']}A) matches IFS")
        elif b.get("result") == "mismatch":
            parts.append(f"the breaker shows {b['amps']}A against {b['ifs']}A in IFS")
        else:
            parts.append(f"the breaker rating ({ev['ifs']['breaker_capacity']}A in IFS) could not be read in the photos")
    text = parts[0] + (", " + ", ".join(parts[1:-1]) if len(parts) > 2 else "") + \
        (" and " + parts[-1] if len(parts) > 1 else "") + "."
    n = m.get("meters_identified") or 0
    if n:
        text += f" The box holds {n} meter{'s' if n != 1 else ''} as far as the labels show."
    return text


def observations(ev: dict) -> list[dict]:
    """Facts code found that the contractor did not report."""
    c = ev["checks"]
    out = []
    rd = c["reading"]
    if rd.get("status") == "FAIL":
        out.append({"observation": f"The contractor entered meter reading {rd['entered']}, but the meter display "
                                   f"shows {rd['display']} kWh.", "image": rd["photos"][0]})
    sp = c["survey_photos"]
    if sp["survey_photos_after_last_delivered"]:
        out.append({"observation": f"The survey answers refer to {sp['survey_photos_after_last_delivered']} photos "
                                   f"taken after the last delivered photo; those photos were not delivered.",
                    "image": ""})
    mem = c.get("membership", {})
    for f in mem.get("name_id_differs", []):
        out.append({"observation": f"The file name of this photo carries different IDs from the rest of the ticket "
                                   f"({mem.get('name_id_reference')}).", "image": f})
    for f in mem.get("probable_ocr_misreads", []):
        out.append({"observation": f"The watermark task number was read as {f['watermark_task']}, one digit away from "
                                   f"the IFS task; probably a reading error.", "image": f["photo"]})
    for d in c["duplicates"]:
        out.append({"observation": "Two photos are the same picture.", "image": d["b"]})
    for qi in c["quality_issues"]:
        what = "too dark" if qi.get("dark") else "blurry"
        out.append({"observation": f"This photo is {what}.", "image": qi["photo"]})
    if c["watermark"].get("gps_spread_m", 0) > 50:
        out.append({"observation": f"The photos were taken up to {c['watermark']['gps_spread_m']} metres apart.",
                    "image": ""})
    return out


def actions(ev: dict, qresults, decision: dict) -> list[str]:
    acts = []
    if all(r.answered == "no" for r in qresults if r.result != "not_asked"):
        return ["Submit the survey answers for this task."]
    for f in ev["checks"].get("membership", {}).get("foreign_by_watermark", []):
        acts.append(f"Remove photo {f['photo']}, which belongs to task {f['watermark_task']}, and confirm the photo set.")
    for n in ev.get("manifest", {}).get("missing", []):
        acts.append(f"Upload the listed photo {n}, which is missing.")
    rep = ev["checks"]["meter"]["replacement"]
    if rep.get("claimed") and not rep.get("shown") and rep.get("status") in ("not_shown", "old_not_shown", "unordered",
                                                                           "ambiguous_same_photo", "wrong_order"):
        new = rep.get("new_meter_reference") or "the new meter"
        acts.append(f"Provide a photo of the old meter before removal and a later photo of the new meter {new} "
                    f"installed in the same position, each with its label readable.")
    for r in qresults:
        if r.result != "fail":
            continue
        if r.qid == "subscription_match" and r.fail_class in ("refer_plate", "cannot_check"):
            acts.append("Provide a clear photo of the subscription number plate on the box.")
        elif r.qid == "breaker_match" and r.fail_class != "reject_breaker":
            acts.append("Provide a clear photo of the breaker showing its rating.")
        elif r.qid == "box_picture":
            acts.append("Provide a photo of the whole meter box from outside.")
        elif r.qid == "site_cleaning":
            acts.append("Provide before and after photos of the site cleaning.")
    seen, uniq = set(), []
    for a in acts:
        if a not in seen:
            seen.add(a)
            uniq.append(a)
    return uniq[:6]


def _outcome_summary(fw: dict, ev: dict, qresults) -> str:
    out = fw["outcome"]
    by_id = {f["id"]: f for f in fw["findings"]}
    lead = _OUTCOME_LEAD.get(out, out)
    disk = fw.get("mode") == "disk"
    unchecked = [r.question for r in qresults if r.result == "not_checked"]
    if out == "approve" and disk:
        text = ("Passed every on-disk check (task, dates, location, photo set and the values code can read)."
                + (f" Not checked by code, accepted as recorded: {', '.join(unchecked)}." if unchecked else ""))
    elif out == "approve":
        text = lead + "."
    else:
        firsts = [by_id[r] for r in fw["outcome_reasons"] if r in by_id][:2]
        gates = [g for g in fw["approval_gates"] if g["gate"] in fw["outcome_reasons"]]
        parts = []
        for f in firsts:
            where = f"photo {f['evidence']['image']}" if f["evidence"]["image"] else ""
            if f["evidence"]["location"]:
                where += f", {f['evidence']['location']}"
            what = _lc(f["observation"] or f["comparison_result"])
            if f["form_ref"]:
                what = f"{f['form_ref']['question']}: {what}"
            parts.append(what + (f" ({where})" if where else ""))
        parts += [_lc(g["text"]) + (f" ({g['detail']})" if g["detail"] else "") for g in gates]
        if out == "pending":
            prov = fw.get("provisional_outcome", "")
            text = lead + (f" so far the result would be {prov.replace('_', ' ')}." if prov and prov != "pending"
                           else " some checks still need the photo review.")
        else:
            text = f"{lead} {'; '.join(parts) or 'a finding requires it'}."
        shown = (out, fw.get("provisional_outcome"), "approve", "pending")
        others = {k: v for k, v in fw["counts"].items() if v and k not in shown}
        if disk and unchecked:
            others.pop("flag", None)
        if others:
            text += " Also: " + ", ".join(f"{v} finding{'s' if v > 1 else ''} {_OUTCOME_WORD.get(k, k)}"
                                          for k, v in others.items()) + "."
        if disk and unchecked:
            text += f" {len(unchecked)} answers need a look at the photos and were not checked by code."
    return f"{text} {_identity_sentence(ev, qresults)}"


def _framework_actions(fw: dict) -> tuple[list[tuple[str, str, str]], list[str]]:
    contractor, specialist = [], []
    for f in fw["findings"]:
        if f["outcome"] in ("return_for_correction", "request_more_evidence") and f["follow_up"]:
            subject = f["form_ref"]["question"] if f["form_ref"] else (f["component"].replace("_", " ") or "Task")
            line = f"{subject}: {f['follow_up']}"
            if all(line != c[1] for c in contractor):
                contractor.append(((f["form_ref"] or {}).get("qid", ""), line, f["follow_up"]))
        elif f["outcome"] == "hold_suspected_hazard":
            img = f["evidence"]["image"]
            specialist.append(f"{f['observation']} Photo {img or '?'}"
                              + (f", {f['evidence']['location']}" if f["evidence"]["location"] else "") + ".")
    return contractor[:12], specialist


def _merge_actions(framework: list[tuple[str, str]], legacy: list[str]) -> list[str]:
    """Legacy actions are specific (they name the photo or meter needed); framework actions add the rest."""
    if legacy == ["Submit the survey answers for this task."]:
        return legacy                       # nothing answered: one action says it all
    out = list(legacy)
    # A legacy action already asks for this item: keep its specific wording only.
    covered = {"subscription_match": "subscription number plate", "breaker_match": "breaker",
               "box_picture": "whole meter box", "site_cleaning": "site cleaning", "action_taken": "new meter"}
    for qid, line, follow in framework:
        if any(follow.rstrip(".") in a for a in legacy) or \
                (qid in covered and any(covered[qid] in a for a in legacy)):
            continue
        if line not in out:
            out.append(line)
    return out


def build_report(ev: dict, qresults, decision: dict, model: dict | None = None, error: str = "",
                 backend: dict | None = None) -> dict:
    model = model or {}
    backend = backend or {}
    simulated = bool(backend.get("simulated"))
    ev = {**ev, "decision": decision}
    fw = ev.get("framework") or {}
    rule = decision["decision_rule"]
    lead = _LEAD.get(decision["decision"], "Not decided yet because")
    legacy_summary = f"{lead} {_reason(rule, ev, qresults, model)}. {_identity_sentence(ev, qresults)}"
    pending = decision.get("pending_questions", []) + decision.get("pending_verifications", [])
    if fw.get("model_review") == "pending" and "photo_review" not in pending:
        pending = pending + ["photo_review"]
    summary = _outcome_summary(fw, ev, qresults) if fw else legacy_summary
    if simulated:
        summary = "SIMULATED RUN (mock model, not a real photo review). " + summary
    if error:
        summary += " The photo review failed, so this result is not final."
    crit = [f["finding"] for f in model.get("safety_findings", [])]
    rep = ev["checks"]["meter"]["replacement"]
    if rep.get("claimed"):
        crit.append(f"Meter replacement reported: old {ev['ifs']['meter_no']}, new "
                    f"{rep.get('new_meter_reference') or 'not given'}; "
                    + ("shown in the photos." if rep.get("shown") else f"not confirmed: {rep.get('reason', '')}."))
    outcome_final = bool(fw.get("outcome_final")) and not error and not simulated
    if simulated:
        result_status = "simulated"          # never final, whatever the outcome
    else:
        result_status = "final" if outcome_final else "provisional"
    contractor, specialist = _framework_actions(fw) if fw else ([], [])
    mr = ev.get("model_request", {})
    return {
        "schema_version": SCHEMA_VERSION,
        "rules": ev.get("rules", {}),
        "task_id": ev["ifs"]["task_id"],
        "task_type": ev["ifs"].get("task_type") or ev["ifs"].get("category", ""),
        # Consumers must act on the outcome only when result_status == "final".
        "result_status": result_status,
        "outcome_final": outcome_final,
        "simulated": simulated,
        "backend": {"name": backend.get("name", ""), "model": backend.get("model", ""),
                    "simulated": simulated, "called": backend.get("called", False)},
        "mode": fw.get("mode", "model"),          # "disk": on-disk checks only, no model
        "outcome": fw.get("outcome", "pending"),
        "provisional_outcome": fw.get("provisional_outcome", ""),
        "outcome_summary": summary,
        "outcome_reasons": fw.get("outcome_reasons", []),
        "pending_checks": pending,
        "error": error,
        "approval_gates": fw.get("approval_gates", []),
        "dimensions": fw.get("dimensions", {}),
        "findings": fw.get("findings", []),
        "actions_for_contractor": _merge_actions(contractor, actions(ev, qresults, decision)),
        "specialist_referrals": specialist,
        "critical_observations": crit,
        "observation_not_reported_by_tech": observations(ev) + model.get("unreported_observations", []),
        "legacy": {
            "decision": decision["decision"], "decision_rule": rule,
            "decision_confidence": decision["decision_confidence"],
            "decision_final": bool(decision.get("decision_final")) and not error and not simulated,
            "rules_true": decision.get("rules_true", []), "decision_summary": legacy_summary,
        },
        "input": {"photo_source": ev.get("manifest", {}).get("source", ""),
                  "photos_listed": len(ev.get("manifest", {}).get("listed", [])),
                  "photos_processed": len(ev["photos"]),
                  "missing": ev.get("manifest", {}).get("missing", []),
                  "extra_not_processed": ev.get("manifest", {}).get("extra", []),
                  "unreadable": ev["checks"].get("unreadable_files", [])},
        "photo_review": {"photos_sent": len(mr.get("photos", [])), "duplicates_sent_once": len(mr.get("duplicates", [])),
                         "omitted": mr.get("omitted", []), "long_side_px": mr.get("long_side"),
                         "image_tokens_est": mr.get("image_tokens_est"),
                         "warnings": model.get("_validation_warnings", [])},
        "survey_definition": decision.get("survey_definition", {}),
        "question_results": [
            {"question": r.question, "severity": r.severity, "original_answer": r.original_answer or r.answer,
             "answer": r.answer, "result": r.result, "evidence": r.evidence, "image_filename": r.image_filename,
             "bbox_2d": r.bbox_2d, "answered": r.answered, "source": r.source}
            for r in qresults],
        "images_processed": len(ev["photos"]),
        "extracted_visual_data": {
            "box_material": model.get("box_material", ""),
            "meters_in_box": ev["checks"]["meter"].get("meters_identified", 0),
            "breaker_rating": f"{ev['checks']['breaker']['amps']}A" if ev["checks"]["breaker"].get("amps") else "",
            "subscription_plate": ", ".join(p["plate"] for p in ev["checks"]["subscription"].get("plates", [])),
            "tightening": model.get("tightening", {}),
        },
    }
