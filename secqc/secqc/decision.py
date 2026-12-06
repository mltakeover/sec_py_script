"""Decision table D1-D21 (prompt section 11), applied in code, with four safeguards the prompt lacks:

  INPUT_INCOMPLETE          a listed photo is missing, unreadable or altered -> refer (checked first)
  FOREIGN_PHOTOS            a photo in the folder carries another task's watermark -> refer
  D2U, D3U, D5U, D6U, D20U  reject-level evidence from ONE source only -> refer, never reject
  MODEL_EVIDENCE_INVALID    the model cited a photo it was not given, or similar -> refer
  DEFINITION_NOT_APPROVED   everything passed, but the survey definition for this task type is not
                            approved -> refer instead of approve

decide() lists every rule that is true, cites the first in ORDER, and says whether the model
(or a pending verification) could still change the outcome.
"""
from __future__ import annotations

from .config import DEFAULT, Config

APPROVE, REJECT, REFER = "approve", "reject", "refer"
ORDER = ["INPUT_INCOMPLETE", "FOREIGN_PHOTOS", "D1", "D1B", "D1C", "D2", "D2U", "D3", "D3U", "MODEL_EVIDENCE_INVALID", "D5", "D5U",
         "D6", "D6U", "D7", "D7B", "D8", "D9", "D10", "D11", "D12", "D13", "D14", "D15", "D16", "D17", "D18",
         "D20", "D20U", "D21", "DEFINITION_NOT_APPROVED", "D19"]
DECISION = {"INPUT_INCOMPLETE": REFER, "FOREIGN_PHOTOS": REFER, "D1": REJECT, "D1B": REFER, "D1C": APPROVE, "D2": REJECT, "D2U": REFER,
            "D3": REJECT, "D3U": REFER, "MODEL_EVIDENCE_INVALID": REFER, "D5": REJECT, "D5U": REFER, "D6": REJECT,
            "D6U": REFER, "D7": REJECT, "D7B": REFER, "D8": REFER, "D9": REFER, "D10": REFER, "D11": REFER,
            "D12": REFER, "D13": REFER, "D14": REFER, "D15": REFER, "D16": REFER, "D17": REFER, "D18": REFER,
            "D20": REJECT, "D20U": REFER, "D21": REFER, "DEFINITION_NOT_APPROVED": REFER, "D19": APPROVE}
CONFIDENCE_EXTRA = {"INPUT_INCOMPLETE": 0.90, "FOREIGN_PHOTOS": 0.85, "D2U": 0.70, "D3U": 0.70, "MODEL_EVIDENCE_INVALID": 0.60,
                    "D5U": 0.70, "D6U": 0.70, "D20U": 0.70, "DEFINITION_NOT_APPROVED": 0.70}
# Rules a pending question could still make true.
_PENDING_CAN_TRIGGER = {
    "meter_number_match": {"D3", "D3U", "D13"}, "subscription_match": {"D5", "D5U", "D16"},
    "breaker_match": {"D6", "D6U", "D17"}, "meter_reachable": {"D7", "D7B", "D10", "D12"},
}
_VERIFY_CAN_TRIGGER = {"task_id": {"D2"}}


def equipment_known(photos: list[dict]) -> bool:
    return any(p.get("ok") and p.get("photo_type") in ("meter", "breaker", "ct") for p in photos)


def input_problems(ticket, photos: list[dict], cfg: Config) -> list[str]:
    m = ticket.manifest
    out = [f"listed photo {n} is missing" for n in m.missing]
    out += [f"photo {n} does not match its listed checksum" for n in m.hash_mismatch]
    out += [f"photo {n} does not match its listed size" for n in m.size_mismatch]
    out += [f"photo list row {r['row']} is invalid: {r['reason']}" for r in m.invalid_rows]
    out += [f"photo {n} is listed more than once" for n in m.duplicate_rows]
    out += list(m.count_problems)
    out += [f"photo {p['file']} cannot be opened" for p in photos if not p.get("ok")]
    if cfg.photo.require_manifest and m.source != "ifs":
        out.append("the input has no photo list")
    if not photos:
        out.append("the ticket has no photos")
    return out


def decide(ticket, checks: dict, qresults: list, model: dict | None = None, photos: list[dict] | None = None,
           cfg: Config = DEFAULT, definition: dict | None = None, verifications: list[dict] | None = None) -> dict:
    model = model or {}
    photos = photos or []
    verifications = verifications or []
    q = {r.qid: r for r in qresults}
    red_fails = [r for r in qresults if r.result == "fail" and r.severity == "red"]
    fc = lambda cls: [r for r in qresults if r.result == "fail" and r.fail_class == cls]   # noqa: E731
    true: dict[str, str] = {}

    problems = input_problems(ticket, photos, cfg)
    if problems:
        true["INPUT_INCOMPLETE"] = "; ".join(problems)

    foreign = checks.get("membership", {}).get("foreign_by_watermark", [])
    if foreign:
        true["FOREIGN_PHOTOS"] = "; ".join(f"photo {f['photo']} shows task {f['watermark_task']}" for f in foreign)

    no_equipment = (model.get("equipment_present") is False) if "equipment_present" in model else None
    if equipment_known(photos):
        no_equipment = False
    loc = checks["location"]
    if no_equipment:
        d = loc.get("distance_m")
        if loc["status"] == "NOT_APPLIED" or d is None or d > cfg.location.no_equipment_reject_m:
            true["D1"] = "no equipment"
        elif d > cfg.location.pass_m:
            true["D1B"] = "no equipment, location near"
        elif loc.get("gps_confirmed"):
            true["D1C"] = "no equipment, location confirmed"
        else:
            true["D1B"] = "no equipment, location not confirmed"

    task = checks["task"]
    if task["status"] == "FAIL":
        true["D2" if task.get("verified") else "D2U"] = "other task"

    meter = checks["meter"]
    if meter["status"] == "REJECTED":
        true["D3" if meter.get("verified_reject") else "D3U"] = "meter mismatch"
    if fc("unverified_reject_meter"):
        true["D3U"] = "meter mismatch, one source"
    if model.get("_validation_errors"):
        true["MODEL_EVIDENCE_INVALID"] = "; ".join(model["_validation_errors"][:3])
    if fc("reject_plate"):
        true["D5"] = "plate mismatch"
    if fc("unverified_reject_plate"):
        true["D5U"] = "plate mismatch, one source"
    if fc("reject_breaker"):
        true["D6"] = "breaker mismatch"
    if fc("unverified_reject_breaker"):
        true["D6U"] = "breaker mismatch, not tied to the IFS meter"
    if fc("reject_unreachable"):
        true["D7"] = "meter not reachable"
    if fc("contradicted_unreachable"):
        true["D7B"] = "not reachable answer contradicted"
    if model.get("phase_order_wrong"):
        true["D8"] = "phase order"
    if model.get("safety_findings") or fc("safety"):
        true["D9"] = "safety"
    if [r for r in fc("contradicted") if r.severity == "red"]:
        true["D10"] = "contradicted"
    if len([r for r in fc("unanswered") if r.severity == "red"]) >= 2:
        true["D11"] = "unanswered"
    if [r for r in fc("cannot_check") if r.severity == "red"]:
        true["D12"] = "cannot check"
    if meter["status"] == "NEEDS_MANUAL_REVIEW" and q.get("meter_number_match") and \
            q["meter_number_match"].result != "pending":
        true["D13"] = "meter not confirmed"
    if checks["watermark"]["photos_with_watermark"] == 0:
        true["D14"] = "no watermark"
    if checks["date"]["status"] == "FAIL":
        true["D15"] = "date"
    if fc("refer_plate"):
        true["D16"] = "plate not confirmed"
    if [r for r in red_fails if r.fail_class in ("other", "unanswered", "meter_unconfirmed", "not_applicable")]:
        true["D17"] = "other red fail"
    if ticket.ifs.sticker_task and [r for r in qresults if r.qid.startswith("sticker_") and r.result == "fail"]:
        true["D18"] = "sticker task"
    if loc["status"] == "FAIL_FAR":
        true["D20" if loc.get("gps_confirmed") else "D20U"] = "location far"
    if loc["status"] == "FAIL_NEAR":
        true["D21"] = "location near"

    pending = [r for r in qresults if r.result == "pending"]
    pending_ver = [v for v in verifications if v.get("status") == "pending"]
    if not true and not pending and not pending_ver:
        true["D19"] = "all red pass"

    ordered = [r for r in ORDER if r in true]
    rule = ordered[0] if ordered else ""
    definition = definition or {}
    if rule in ("D19", "D1C") and not definition.get("approved", False) and \
            not cfg.questions.allow_approve_with_unapproved_definition:
        true["DEFINITION_NOT_APPROVED"] = f"survey definition '{definition.get('key', '?')}' is not approved"
        ordered = [r for r in ORDER if r in true]
        ordered.remove(rule)
        rule = "DEFINITION_NOT_APPROVED"
        ordered.insert(0, rule)
    decision = DECISION.get(rule, "")

    could_fire: set[str] = set()
    for r in pending:
        could_fire |= _PENDING_CAN_TRIGGER.get(r.qid, {"D9", "D10", "D12", "D17", "D18"})
    for v in pending_ver:
        could_fire |= _VERIFY_CAN_TRIGGER.get(v["vid"], set())
    if pending or pending_ver:
        could_fire |= {"D8", "D9", "MODEL_EVIDENCE_INVALID"}
    if no_equipment is None and not equipment_known(photos):
        could_fire |= {"D1", "D1B", "D1C"}
    if not rule:
        rule_final = decision_final = False
        decision = "pending"
    elif not pending and not pending_ver:
        rule_final = decision_final = True
    else:
        earlier = [x for x in could_fire if ORDER.index(x) < ORDER.index(rule)]
        rule_final = not earlier
        decision_final = all(DECISION[x] == decision for x in earlier)
    conf = cfg.decision.confidence.get(rule, CONFIDENCE_EXTRA.get(rule, 0.0)) if rule else 0.0
    return {
        "decision": decision, "decision_rule": rule, "decision_confidence": round(conf, 2),
        "rules_true": ordered, "rule_details": {k: true[k] for k in ordered},
        "rule_final": bool(rule_final), "decision_final": bool(decision_final),
        "pending_questions": [r.qid for r in pending],
        "pending_verifications": [v["vid"] for v in pending_ver],
        "possible_rules_from_pending": sorted(could_fire, key=ORDER.index),
        "survey_definition": {"key": definition.get("key", ""), "approved": definition.get("approved", False)},
    }
