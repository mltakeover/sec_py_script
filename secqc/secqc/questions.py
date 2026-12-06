"""Settle every survey question that code can settle; list the rest for the model.

fail_class tells the decision table which rule a failed question triggers:
  unanswered, cannot_check (D12), contradicted (D10), reject_meter (D3), meter_unconfirmed (D13),
  reject_plate (D5), refer_plate (D16), reject_breaker (D6), reject_unreachable (D7),
  contradicted_unreachable (D7B), safety (D9), sticker (D18 on sticker tasks), other (D17),
  unverified_reject_meter / _plate / _breaker (D3U / D5U / D6U: reject-level evidence from only one
  source -> refer, never reject), not_applicable (the photo review says the question does not apply)

result "not_verifiable" (v0.4, SEC framework): the answer concerns something photographs cannot establish
(tightening torque, supply source). It is recorded as a flag with the supporting record it needs and never
blocks approval on its own; it is never a "pass" either.

Which questions a ticket must answer comes from survey_definitions.json (per task type):
a required question that is missing is UNANSWERED; one the definition does not list is NOT ASKED.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .catalogue import IE_QUESTIONS, MM_QUESTIONS, QUESTIONS, YELLOW, claims_in, definition_for, is_generic
from .config import DEFAULT, Config
from .ticket import Ticket


@dataclass
class QResult:
    qid: str
    question: str
    severity: str
    answer: str
    answered: str               # yes | no
    result: str                 # pass | fail | pending | not_asked | not_verifiable | not_checked (on-disk mode)
    fail_class: str = ""
    evidence: str = ""
    image_filename: str = ""
    source: str = "code"        # code | model
    model_task: str = ""        # what the model must decide when result == pending
    provisional: str = ""       # code's provisional result while the model has not answered
    original_answer: str = ""   # the answer exactly as recorded; never replaced (framework section 4D)
    form_key: str = ""          # the survey field it came from
    bbox_2d: list = field(default_factory=list)   # where in image_filename (0-1000 relative), if the model said

    def to_dict(self):
        return asdict(self)


def _meter_photo(checks: dict) -> str:
    photos = checks["meter"].get("confirmed_in_photos") or []
    return photos[0] if photos else ""


def settle_questions(ticket: Ticket, checks: dict, cfg: Config = DEFAULT, definition: dict | None = None) -> list[QResult]:
    d = definition or definition_for(ticket.ifs.task_type, ticket.ifs.category)
    qlist = IE_QUESTIONS if d.get("question_list") == "IE" else MM_QUESTIONS
    required = {q for q, _ in qlist} if cfg.questions.strict_missing else set(d.get("required", []))
    missing_extras = [x for x in d.get("required_extras", []) if not (ticket.survey.extras.get(x) or "").strip()]
    out = []
    for qid, sev in qlist:
        name = QUESTIONS[qid][0]
        a = ticket.survey.answers.get(qid)
        if a is None:
            if qid in required:
                out.append(QResult(qid, name, sev, "Not Answered", "no", "fail", "unanswered",
                                   "The contractor did not answer this question."))
            else:
                out.append(QResult(qid, name, sev, "Not asked", "no", "not_asked",
                                   evidence=f"The survey for {d['key']} tickets does not ask this question."))
            continue
        if not a.answered:
            out.append(QResult(qid, name, sev, "Not Answered", "no", "fail", "unanswered",
                               "The contractor did not answer this question."))
            continue
        r = QResult(qid, name, sev, a.english(), "yes", "pending", original_answer=a.raw,
                    form_key=ticket.survey.source_keys.get(qid, ""))
        _settle(r, a, ticket, checks, missing_extras)
        out.append(r)
    return out


def _pending(r: QResult, task: str, provisional: str = "") -> None:
    r.result, r.source, r.model_task, r.provisional = "pending", "model", task, provisional


def _settle(r: QResult, a, t: Ticket, c: dict, missing_extras: list[str] = ()) -> None:   # noqa: C901 - one branch per question
    v = a.value
    meter = c["meter"]
    q = r.qid

    if q == "meter_number_match":
        if v == "Incorrect":
            r.result, r.fail_class, r.evidence = "fail", "other", "The contractor answered that the meter number is not correct."
        elif meter["status"] == "APPROVED":
            r.result, r.evidence, r.image_filename = "pass", meter["reason"], _meter_photo(c)
        elif meter["status"] == "REJECTED":
            r.result, r.fail_class, r.evidence = "fail", "reject_meter", meter["reason"]
            r.image_filename = _meter_photo(c)
        else:
            _pending(r, "Read the printed serial on every meter label in the box (3 letters + 13 digits). "
                        "Report each serial with its photo, and say whether any meter's label cannot be read.")
            r.evidence = meter["reason"]

    elif q == "torque_wrench_picture":
        r.result = "not_verifiable"
        r.evidence = ("Tightening cannot be verified from photographs. An approved supporting record is required: "
                      "the torque value, its unit and the terminal it was applied to.")
        if a.kind == "attachment":
            r.evidence = "The torque wrench picture is not among the delivered photos. " + r.evidence

    elif q == "cable_picture":
        _pending(r, "Does any photo show the company cable connected at the breaker or meter terminals?")

    elif q == "lug_screw":
        if v in ("Done", "35", "22", "55"):
            # Visible screw condition is reported by the photo review as terminal observations.
            r.result = "not_verifiable"
            r.evidence = (f"The contractor recorded \"{a.english()}\". Tightening torque cannot be verified from "
                          "photographs, and a value in the form is not an acceptance limit; an approved supporting "
                          "record is required. Visible screw and lug condition is checked with the terminals.")
        else:
            r.result, r.fail_class, r.evidence = "fail", "other", f"The contractor answered \"{a.english()}\"."

    elif q == "meter_picture":
        if meter["status"] in ("APPROVED", "REJECTED") or meter.get("physical_meter"):
            r.result, r.evidence = "pass", "A photo shows the meter with a readable label and display."
            r.image_filename = _meter_photo(c)
        else:
            _pending(r, "Does any photo show the meter with its label and display readable?")

    elif q == "box_picture":
        _pending(r, "Does any photo show the whole meter box from outside (open or closed)?")

    elif q == "ct_ratio_match":
        kind = c["meter_kind"]
        if kind == "direct":
            if v == "Incorrect":
                r.result, r.fail_class = "fail", "other"
                r.evidence = "The contractor answered Incorrect for the CT ratio on a direct meter."
            else:
                r.result, r.evidence = "pass", "This is a direct meter with no CTs, so the answer is accepted."
        elif kind == "ct":
            if v != "Correct":
                r.result, r.fail_class = "fail", "other"
                r.evidence = f"The contractor answered \"{a.english()}\" for a CT meter."
            else:
                _pending(r, "Read the CT ratio label (for example 200/5) on the current transformers.")
        else:
            r.result, r.fail_class, r.evidence = "fail", "other", "The meter type is not known, so the CT ratio cannot be checked."

    elif q == "site_cleaning":
        _pending(r, "Compare the first and last photos of the area around the box: is the site clean at the end "
                    "(no rubbish, cable pieces or removed parts)? Say 'cannot be checked' if only one stage is shown.")

    elif q == "meter_reachable":
        meter_seen = bool(meter.get("physical_meter"))
        if v == "Yes":
            if meter_seen:
                r.result, r.evidence = "pass", "The meter is in place and its label was read, as the contractor said."
                r.image_filename = _meter_photo(c)
            else:
                _pending(r, "Is the meter in place and not blocked?")
        elif v == "No":
            if meter_seen:
                r.result, r.fail_class = "fail", "contradicted_unreachable"
                r.evidence = (f"The contractor answered No ({a.detail or a.raw}), but the photos show the meter "
                              f"in place with its label readable.")
                r.image_filename = _meter_photo(c)
            else:
                _pending(r, "The contractor says the meter cannot be reached. Do the photos show the box open or "
                            "work done on the meter (contradiction), or a blocked/missing meter (agreement)?")
        else:
            _pending(r, "Is the meter in place and not blocked?")

    elif q == "subscription_match":
        sub = c["subscription"]
        if v == "Incorrect":
            r.result, r.fail_class, r.evidence = "fail", "reject_plate", "The contractor answered that the subscription number is not correct."
        elif not t.ifs.subs_nbr:
            r.result, r.fail_class, r.evidence = "fail", "refer_plate", "IFS has no subscription number, so the plate cannot be checked."
        elif sub["result"] == "match":
            r.result = "pass"
            pl = sub["plates"][0]
            r.evidence = f"The plate reads {pl['plate']}, which matches IFS {t.ifs.subs_nbr}."
            r.image_filename = pl["photos"][0]
        elif sub["result"] == "mismatch_reject":
            pl = sub["plates"][0]
            r.result, r.fail_class = "fail", "reject_plate"
            r.evidence = f"The plate reads {pl['plate']}, but IFS has {t.ifs.subs_nbr}."
            r.image_filename = pl["photos"][0]
        else:
            _pending(r, "Find the subscription number plate (digits split by slashes) on the box door, frame, wall "
                        "or meter body, including handwritten or faint ones. Read every digit; say which compartment "
                        "it belongs to. Do not report a meter serial, SEC contract number or date.")
            if sub["result"] in ("mismatch_refer", "mismatch_corroborated"):
                r.provisional = "fail"

    elif q == "breaker_match":
        b = c["breaker"]
        if v in ("Incorrect",):
            r.result, r.fail_class, r.evidence = "fail", "other", "The contractor answered that the breaker is not correct."
        elif b["status"] == "CONFIRMED" and b["result"] == "match":
            r.result = "pass"
            r.evidence = f"The breaker shows {b['amps']}A, which matches IFS."
            r.image_filename = b["readings"][0]["photo"]
            if b.get("above_meter_max"):
                r.result, r.fail_class = "fail", "other"
                r.evidence = f"The breaker shows {b['amps']}A, above the meter's maximum of {b['meter_max_a']}A."
        elif b["status"] == "CONFIRMED" and b["result"] == "mismatch" and b.get("verified_for_reject"):
            r.result, r.fail_class = "fail", "reject_breaker"
            r.evidence = f"The breaker shows {b['amps']}A, but IFS has {b['ifs']}A."
            r.image_filename = b["readings"][0]["photo"]
        elif b["result"] == "mismatch":
            _pending(r, f"Code read {b['amps']}A on a breaker but could not tie it to the IFS meter. Find the "
                        "breaker that feeds the IFS meter and read its amperage.", provisional="fail")
        else:
            _pending(r, "Read the amperage printed on the IFS meter's breaker (handle, body or label). A rating "
                        "printed on the meter, such as 10(100)A, is not the breaker's.")

    elif q == "supply_source":
        r.result = "not_verifiable"
        r.evidence = "The source of supply cannot be established from photographs; it needs system data or an inspection record."

    elif q == "box_material":
        _pending(r, f"The contractor answered {a.english()}. From a photo of the whole box from outside, is it "
                    "fiber (one moulded shell, rounded corners) or steel (flat sheets, screws/hinges at the edge, "
                    "rust streaks, welded seams)? Name the sign you see, or say 'cannot be checked'.")

    elif q == "meter_box_type":
        n = meter.get("meters_identified", 0)
        _pending(r, f"The contractor answered {a.english()}. Count the meter displays in the box (not breakers, "
                    f"not a bus-bar-only compartment). Code read {n} distinct meter label(s).")

    elif q in ("box_status", "breaker_condition", "meter_condition", "ct_condition"):
        part = {"box_status": "box", "breaker_condition": "breaker", "meter_condition": "meter",
                "ct_condition": "current transformers"}[q]
        if q == "ct_condition" and c["meter_kind"] == "direct" and v in ("Not applicable", "Not present", "Good"):
            _pending(r, "This is a direct meter: do any photos show CT rings around the cables?", provisional="pass")
        else:
            _pending(r, f"The contractor answered {a.english()} for the {part}. Compare the answer with the "
                        f"{part} as photographed: burn, charring or melting marks, cracks, fractures, deformation, "
                        f"rust eaten through, loose mounting, water damage or broken parts make 'Good' inconsistent. "
                        f"Dust and light weathering are not damage. Report each defect as an observation too.")

    elif q == "action_taken":
        claims = claims_in(a.raw)
        rep = meter["replacement"]
        if not a.raw.strip() or is_generic(a.raw):
            r.result, r.fail_class = "fail", "other"
            r.evidence = "The contractor's answer is only generic text, so the work cannot be checked."
        elif "maintenance_not_done" in claims:
            r.result, r.fail_class, r.evidence = "fail", "other", "The contractor answered that the maintenance was not done."
        elif "new_meter_number" in missing_extras:
            r.result, r.fail_class, r.evidence = "fail", "other", "The contractor did not give the new meter number."
        elif rep.get("claimed") and rep.get("status") == "pending_position_check":
            # The replacement itself is decided by its own structured check (judgment._merge_replacement).
            _pending(r, "The meter replacement is checked separately. List any OTHER work the contractor names and "
                        f"say whether the earliest and latest photos of that part show it done: {a.raw}",
                     provisional="fail")
        elif rep.get("claimed") and rep.get("status") != "confirmed":
            r.result, r.fail_class = "fail", "cannot_check"
            r.evidence = f"The contractor reports a meter replacement, but {rep.get('reason', 'it is not shown')}."
        else:
            _pending(r, "List every piece of work the contractor names and say whether the earliest and latest "
                        f"photos of that part show it done. Contractor's answer: {a.raw}", )

    elif q == "remarks":
        if is_generic(a.raw):
            r.result, r.fail_class = "fail", "other"
            r.evidence = "The remark is only generic text."
        else:
            _pending(r, f"Do the photos support this remark? Remark: {a.raw}")

    elif q.startswith("sticker_"):
        where = "meter box" if q.endswith("_box") else "meter"
        if q.startswith("sticker_placed"):
            _pending(r, f"Contractor: {a.english()} to placing a warning sticker on the {where}. Compare the first "
                        f"and last photos of the {where}: is there a new separate sticker label at the end?")
        else:
            _pending(r, f"Contractor: {a.english()} to a warning sticker already on the {where}. In the first photos, "
                        f"is there a separate sticker label (own edge/border) on the {where}? Printed faceplate "
                        f"text is not a sticker. If the place where it would be is not visible, answer "
                        f"insufficient_evidence; never call it absent.")
        if r.severity == YELLOW and not t.ifs.sticker_task:
            r.provisional = r.provisional or ""
    else:
        _pending(r, f"Check the answer \"{a.english()}\" against the photos.")


# --------------------------------------------------------------------------- on-disk mode (no model)

# Answers only a look at the photos can judge. On disk they are accepted as recorded and flagged.
VISUAL_ONLY = {"box_picture", "cable_picture", "meter_picture", "site_cleaning", "box_material", "meter_box_type",
               "box_status", "breaker_condition", "meter_condition", "ct_condition", "sticker_placed_meter",
               "sticker_placed_box", "sticker_exists_box", "sticker_exists_meter", "remarks", "action_taken",
               "meter_reachable"}
NOT_CHECKED = "Not checked by code: this answer needs a look at the photos, so it is accepted as recorded."


_DISK_WORDING = [
    ("OCR found no printed plate; the model looks for handwritten or faint plates",
     "no printed subscription plate could be read in the photos"),
    ("so the model must check the other labels", "so a person must check the other labels"),
    ("the model must pick the IFS meter's breaker", "code cannot tell which one is the IFS meter's breaker"),
    ("no breaker rating read by OCR", "no breaker rating could be read in the photos"),
]


def _disk_wording(text: str) -> str:
    for old, new in _DISK_WORDING:
        text = text.replace(old, new)
    return text


def settle_on_disk(qresults: list[QResult], ticket: Ticket, checks: dict) -> list[QResult]:
    """Settle every question still waiting for the photo review, without a model.

    Visual answers -> result "not_checked" (accepted as recorded, flagged, never blocks).
    Identity values code could not read or confirm (meter serial, plate, breaker, CT ratio) -> fail
    "cannot_check": the ticket goes to referral, because an on-disk check did not pass.
    A contractor's "meter cannot be reached" is a claim about the visit, so it is referred, not accepted.
    """
    why = {
        "meter_number_match": checks["meter"].get("reason") or "the meter label could not be read in any photo",
        "subscription_match": checks["subscription"].get("reason") or "no subscription plate could be read",
        "breaker_match": checks["breaker"].get("reason") or "the breaker rating could not be read",
        "ct_ratio_match": "the CT ratio label could not be read",
    }
    for r in qresults:
        if r.result != "pending":
            continue
        r.source = "code"
        if r.qid == "meter_reachable" and r.answer.startswith("No"):
            r.result, r.fail_class = "fail", "cannot_check"
            r.evidence = ("The contractor says the meter cannot be reached; code cannot confirm this from the photos, "
                          "so a person must check.")
        elif r.qid in VISUAL_ONLY:
            r.result, r.fail_class, r.evidence = "not_checked", "", NOT_CHECKED
        elif r.qid in why:
            r.result, r.fail_class = "fail", "cannot_check"
            reason = _disk_wording(why[r.qid]).rstrip(".")
            if reason[:1].isupper() and not reason[:2].isupper():
                reason = reason[:1].lower() + reason[1:]
            r.evidence = f"Could not be confirmed on disk: {reason}."
        else:
            r.result, r.fail_class, r.evidence = "not_checked", "", NOT_CHECKED
    return qresults
