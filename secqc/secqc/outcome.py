"""Ticket outcome under SEC's proposed AI-Based Quality Assurance framework (Meter_Maintenance_Phase_2_1_1).

Every check becomes a FINDING with its own outcome; the worst finding decides the ticket:

  hold_suspected_hazard   a burn, charring, melting, arcing, exposed conductor or insulation damage that is not
                          shown corrected (high confidence). Hold quality approval; refer urgently to the specialist.
  human_review            the evidence cannot be trusted as it stands (incomplete or mixed photo set, model
                          evidence that fails validation, a mismatch from one source only), a component claimed not
                          applicable, a suspected hazard below the confidence threshold, an unapproved survey form.
  return_for_correction   inconsistent answers, unrecorded visible defects, defects still present after the work,
                          verified identity mismatches, missing answers.
  request_more_evidence   a required component, view or terminal not documented; a check the photos cannot
                          support; corrective work whose after-photo does not show the place.
  approve                 every approval gate passes and no finding is worse than a flag.

  flag                    recorded for the reviewer, never blocks approval (for example tightening, which photos
                          cannot verify).

The legacy decision table (decision.py, D1-D21) still runs and is reported as "legacy" for shadow comparison;
its evidence-integrity rules (photo set, task, date, location) feed findings here.
"""
from __future__ import annotations

from .catalogue import claims_in
from .config import DEFAULT, Config
from .judgment import CRITICAL_TYPES, required_components, unresolved

APPROVE, RETURN, REQUEST, HOLD, HUMAN = ("approve", "return_for_correction", "request_more_evidence",
                                         "hold_suspected_hazard", "human_review")
FLAG, NONE, PENDING = "flag", "none", "pending"
_CONF = {"low": 0, "medium": 1, "high": 2}

# Legacy evidence-integrity rules -> framework outcome (workflow step A: does the evidence belong to the task?)
INTEGRITY_RULES = {
    "INPUT_INCOMPLETE": (HUMAN, "The photo set for this task is incomplete or altered."),
    "FOREIGN_PHOTOS": (HUMAN, "Photos from another task are mixed into this task."),
    "MODEL_EVIDENCE_INVALID": (HUMAN, "The photo review returned evidence that does not match the supplied photos."),
    "D1": (REQUEST, "No photo shows the meter or any electrical equipment, and the location is not confirmed."),
    "D1B": (REQUEST, "No photo shows the meter or any electrical equipment."),
    "D1C": (HUMAN, "No electrical equipment is shown although the location matches; any 'not applicable' needs a "
                   "documented, reviewed justification."),
    "D2": (RETURN, "The photos carry another task's number (confirmed by two readings)."),
    "D2U": (HUMAN, "One photo's watermark shows another task number; this is not confirmed."),
    "D14": (HUMAN, "No photo has a readable watermark, so task, date and place cannot be checked."),
    "D15": (HUMAN, "The photo dates differ from the IFS work day."),
    "D20": (RETURN, "The photos were taken far from the task location (confirmed)."),
    "D20U": (HUMAN, "The photo location is far from the task location, but this is not confirmed."),
    "D21": (HUMAN, "The photo location is some distance from the task location."),
}

# Question fail_class -> (comparison result, outcome for a red question). Yellow questions become flags.
_FAIL = {
    "unanswered": ("not_recorded", RETURN),
    "cannot_check": ("insufficient_evidence", REQUEST),
    "contradicted": ("inconsistent", RETURN),
    "safety": ("inconsistent", HOLD),
    "reject_meter": ("inconsistent", RETURN),
    "reject_plate": ("inconsistent", RETURN),
    "reject_breaker": ("inconsistent", RETURN),
    "unverified_reject_meter": ("inconsistent_unconfirmed", HUMAN),
    "unverified_reject_plate": ("inconsistent_unconfirmed", HUMAN),
    "unverified_reject_breaker": ("inconsistent_unconfirmed", HUMAN),
    "meter_unconfirmed": ("insufficient_evidence", REQUEST),
    "refer_plate": ("insufficient_evidence", REQUEST),
    "reject_unreachable": ("consistent", RETURN),          # answer and photos agree: the work was not possible
    "contradicted_unreachable": ("inconsistent", RETURN),
    "not_applicable": ("not_applicable", HUMAN),
    "other": ("inconsistent", RETURN),
}

_FOLLOW = {
    HOLD: "Hold quality approval and refer urgently to the specialist under the approved safety procedure.",
    HUMAN: "A reviewer must confirm this before the task can close.",
    RETURN: "Return to the contractor for data correction or technical rectification.",
    REQUEST: "Request additional photographs or records; do not conclude the component is safe.",
    FLAG: "Recorded for the reviewer; does not block approval.",
    NONE: "",
}


def _question_follow_up(fail_class: str, out: str) -> str:
    if out in (FLAG, HOLD, HUMAN):
        return _FOLLOW[out]
    return {
        "unanswered": "Answer this question in the survey.",
        "cannot_check": "Provide a clear photo that shows this item.",
        "meter_unconfirmed": "Provide a clear photo of the meter label with every character readable.",
        "refer_plate": "Provide a clear photo of the subscription number plate on the box.",
        "reject_unreachable": "The meter could not be reached, so the task is not complete.",
        "contradicted_unreachable": "Correct the answer: the photos show the meter was reached.",
        "other": "Correct the answer or complete the work, then resubmit.",
    }.get(fail_class, "Correct the answer or the work so that it matches the photos, then resubmit.")


def _where(bbox: list) -> str:
    """Plain-English place in the photo from a 0-1000 bounding box."""
    if not bbox or len(bbox) != 4:
        return ""
    cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    v = "upper" if cy < 333 else ("lower" if cy > 666 else "middle")
    h = "left" if cx < 333 else ("right" if cx > 666 else "centre")
    return "centre of the photo" if (v, h) == ("middle", "centre") else f"{v} {h} of the photo"


class _Findings:
    def __init__(self, ev: dict):
        self.items: list[dict] = []
        ifs = ev["ifs"]
        self.task_ref = {"task_id": ifs.get("task_id", ""), "task_type": ifs.get("task_type") or ifs.get("category", "")}
        self.form = ev.get("survey_definition", {}).get("key", "")

    def add(self, dimension: str, outcome: str, *, component: str = "", side: str = "", comparison: str = "",
            observation: str = "", image: str = "", bbox: list | None = None, confidence: str = "",
            limits: str = "", risk: str = "", follow_up: str = "", source: str = "code", qr=None,
            rule: str = "") -> dict:
        f = {
            "id": f"F{len(self.items) + 1:02d}",
            "dimension": dimension,
            "task_ref": self.task_ref,
            "form_ref": ({"form": self.form, "qid": qr.qid, "question": qr.question, "field": qr.form_key}
                         if qr is not None else None),
            "original_answer": (qr.original_answer or qr.answer) if qr is not None else "",
            "answer_english": qr.answer if qr is not None else "",
            "component": component,
            "side": side,
            "evidence": {"image": image, "bbox_2d": list(bbox or []), "location": _where(bbox or [])},
            "comparison_result": comparison,
            "observation": observation,
            "visibility_limits": limits,
            "confidence": confidence,
            "risk": risk,
            "follow_up": follow_up or _FOLLOW.get(outcome, ""),
            "outcome": outcome,
            "source": source,
            "rule": rule,
            "review": {"reviewer_decision": "", "resolution": ""},
        }
        self.items.append(f)
        return f


_Q_COMPONENT = {"meter_number_match": "meter", "meter_picture": "meter", "meter_condition": "meter",
                "box_picture": "meter_box", "box_material": "meter_box", "box_status": "meter_box",
                "meter_box_type": "meter_box", "breaker_match": "circuit_breaker",
                "breaker_condition": "circuit_breaker", "ct_ratio_match": "current_transformers",
                "ct_condition": "current_transformers", "lug_screw": "utility_terminals",
                "torque_wrench_picture": "utility_terminals", "cable_picture": "utility_cables",
                "sticker_placed_meter": "warning_labels", "sticker_placed_box": "warning_labels",
                "sticker_exists_box": "warning_labels", "sticker_exists_meter": "warning_labels",
                "subscription_match": "meter_box"}


def evaluate(ev: dict, qresults: list, model: dict | None, legacy: dict, ticket, cfg: Config = DEFAULT,
             definition: dict | None = None, model_done: bool = False, error: str = "", disk: bool = False) -> dict:
    """Build every finding, the approval gates and the ticket outcome.

    disk=True (on-disk mode, no model): only what code checks on disk counts. Answers that need a look at
    the photos are flagged "not checked" and accepted as recorded; component coverage and visible defects
    are not assessed, and their gates (G1, G3) read "not checked" instead of blocking."""
    fc = cfg.framework
    model = model or {}
    definition = definition or {}
    F = _Findings(ev)
    task_key = (ev["ifs"].get("task_type") or ev["ifs"].get("category") or "").upper()
    correction_task = task_key in [t.upper() for t in fc.correction_tasks]
    act = lambda conf: _CONF.get(conf or "low", 0) >= _CONF.get(fc.act_confidence, 2)   # noqa: E731

    # A. Does the evidence belong to the task? (legacy integrity rules)
    for rule in legacy.get("rules_true", []):
        if rule in INTEGRITY_RULES:
            out, text = INTEGRITY_RULES[rule]
            detail = (legacy.get("rule_details") or {}).get(rule, "")
            F.add("evidence_integrity", out, comparison="", observation=text + (f" ({detail})" if detail else ""),
                  risk="evidence", rule=rule)

    # D. Answer consistency: one record per survey question.
    for r in qresults:
        if r.result == "not_asked":
            continue
        comp = _Q_COMPONENT.get(r.qid, "")
        yellow = r.severity == "yellow" and not (r.qid.startswith("sticker_") and ticket.ifs.sticker_task)
        if r.result == "pass":
            F.add("consistency", NONE, component=comp, comparison="consistent", observation=r.evidence,
                  image=r.image_filename, bbox=r.bbox_2d, source=r.source, qr=r)
        elif r.result == "not_checked":
            F.add("consistency", FLAG, component=comp, comparison="not_checked", observation=r.evidence,
                  risk="record", follow_up="Accepted as recorded; not checked by code.", source="code", qr=r)
        elif r.result == "not_verifiable":
            F.add("consistency", FLAG, component=comp, comparison="not_verifiable", observation=r.evidence,
                  risk="record", follow_up="Approved supporting record required; not verifiable from photographs.",
                  source=r.source, qr=r)
        elif r.result == "pending":
            F.add("consistency", PENDING, component=comp, comparison="pending", observation=r.model_task,
                  source="model", qr=r)
        else:
            comparison, out = _FAIL.get(r.fail_class, ("inconsistent", RETURN))
            if yellow and out not in (HOLD,) and fc.yellow_is_flag:
                out = FLAG
            risk = "critical" if out == HOLD else ("record" if r.fail_class in ("unanswered", "other") else "evidence"
                                                   if comparison == "insufficient_evidence" else "consistency")
            F.add("consistency", out, component=comp, comparison=comparison, observation=r.evidence,
                  image=r.image_filename, bbox=r.bbox_2d, risk=risk, source=r.source, qr=r,
                  follow_up=_question_follow_up(r.fail_class, out))

    # Tightening claimed in the work description but not covered by a tightening question.
    action = next((r for r in qresults if r.qid == "action_taken"), None)
    tq = [r for r in qresults if r.qid in ("lug_screw", "torque_wrench_picture") and r.result != "not_asked"]
    if action is not None and "terminals_tightened" in claims_in(action.original_answer or action.answer) and not tq:
        F.add("consistency", FLAG, component="utility_terminals", comparison="not_verifiable",
              observation="The contractor reports tightening. Tightening is not verifiable from photographs.",
              risk="record", follow_up="Approved supporting record required: torque value, unit and terminal.")
    tg = model.get("tightening") or {}
    if model_done and tg.get("torque_wrench_visible") and not tg.get("linked_to_terminal"):
        F.add("consistency", FLAG, component="utility_terminals", comparison="insufficient_evidence",
              observation="A torque wrench is photographed, but no photo links it to a specific terminal and reading: "
                          "insufficient evidence that tightening was performed.", image=tg.get("image", ""),
              risk="record", source="model",
              follow_up="Approved supporting record required: torque value, unit and terminal.")

    # Meter reading entered vs display (verified by a second reading before it can return the ticket).
    rd = ev["checks"].get("reading", {})
    if rd.get("status") == "FAIL":
        out = RETURN if rd.get("verified") else FLAG
        F.add("consistency", out, component="meter", comparison="inconsistent" if rd.get("verified") else
              "inconsistent_unconfirmed", observation=f"The recorded meter reading is {rd.get('entered')}, but the "
              f"display shows {rd.get('display')} kWh" + ("." if rd.get("verified") else " (one reading only)."),
              image=(rd.get("photos") or [""])[0], risk="record")

    # B/C. Documentation completeness and visible technical condition (need the photo review).
    gates_pending = not model_done and not disk
    req = required_components(ev, fc)
    comps = {c["component"]: c for c in model.get("components", [])} if model_done else {}
    undocumented, na = [], []
    if model_done and not disk:
        for name in req:
            if name not in comps:
                comps[name] = {"component": name, "coverage": "not_reported", "images": [], "limits": "",
                               "na_reason": "", "side_basis": "not_relevant"}
        for name, cp in comps.items():
            cov = cp.get("coverage")
            required = name in req
            imgs = cp.get("images") or []
            if cov == "clear":
                out, text = NONE, "Documented clearly."
            elif cov == "partial":
                out, text = (REQUEST if required else NONE), "Only partly visible."
            elif cov == "not_shown":
                out, text = (REQUEST if required else NONE), "Not shown in any photo."
            elif cov == "not_applicable":
                out, text = (HUMAN if required else NONE), f"Reported not applicable: {cp.get('na_reason') or 'no reason given'}."
                na.append(name)
            else:   # not_reported
                out, text = (HUMAN if required else NONE), "The photo review did not report this component."
            if required and cov in ("partial", "not_shown"):
                undocumented.append(name)
            if required and cov == "not_reported":
                undocumented.append(name)
            limits = cp.get("limits", "")
            F.add("documentation", out, component=name, comparison="documented" if cov == "clear" else cov,
                  observation=text, image=imgs[0] if imgs else "", limits=limits,
                  risk="evidence" if out != NONE else "", source="model",
                  follow_up=(f"Provide a clear photo of the {name.replace('_', ' ')}." if out == REQUEST else ""))
            if name.endswith(("terminals", "cables")) and cov == "clear" and cp.get("side_basis") == "not_determined":
                F.add("documentation", FLAG, component=name, comparison="side_not_determined",
                      observation="Side could not be determined from the wiring arrangement or cable routing.",
                      source="model")
        views = {v.get("view"): v for v in model.get("evidence_views", [])}
        for view in fc.required_views:
            v = views.get(view)
            if v is None or v.get("covered") == "not_shown":
                F.add("documentation", REQUEST, comparison="not_shown",
                      observation=f"Required view missing: {view.replace('_', ' ')}.", risk="evidence", source="model",
                      follow_up=f"Provide the {view.replace('_', ' ')} photo.")

        if model.get("phase_order_wrong") and not any(o.get("type") == "wrong_phase_order"
                                                      for o in model.get("observations", [])):
            F.add("condition", FLAG, comparison="unclear", observation="The photo review reports a wrong phase "
                  "order but did not locate it.", risk="defect", source="model",
                  follow_up="Reviewer to check the phase order in the photos.")

        # One record per terminal and per cable route (framework section 8).
        for cn in model.get("connections", []):
            state = cn.get("state")
            side = cn.get("side", "")
            side_txt = "Side could not be determined. " if side == "side_not_determined" else ""
            if state == "no_visible_defect":
                out, text = NONE, (f"{side_txt}No visible defect. Tightness and contact quality cannot be "
                                   f"established from photographs.")
            elif state == "defect_seen":
                out, text = NONE, f"{side_txt}Defect seen; see the observation for this connection."
            else:
                out, text = REQUEST, f"{side_txt}Not clear enough to inspect."
            if cn.get("kind") == "terminal" and cn.get("cables_at_terminal"):
                text += f" {cn['cables_at_terminal']} cable(s) counted, for review against the approved specification."
            comp = ("utility_" if side == "utility" else "customer_" if side == "customer" else "") + \
                   ("terminals" if cn.get("kind") == "terminal" else "cables")
            F.add("documentation", out, component=comp, side=side,
                  comparison="documented" if state != "not_clear" else "insufficient_evidence",
                  observation=f"{cn.get('ref', '')} {cn.get('where', '')}: {text}".strip(), image=cn.get("image", ""),
                  bbox=cn.get("bbox_2d"), source="model",
                  follow_up=("Provide a close photo of this terminal or cable route." if out == REQUEST else ""))

        # Technical condition: every observation.
        for o in model.get("observations", []):
            critical = o.get("type") in CRITICAL_TYPES
            conf = o.get("confidence", "low")
            open_ = unresolved(o)
            reported = o.get("reported_by_contractor", "unclear")
            after = o.get("after_status", "")
            outs = []
            if critical and open_:
                outs.append((HOLD if act(conf) else HUMAN,
                             "Suspected hazard, not shown corrected." if act(conf) else
                             "Possible hazard; confidence below the threshold, so a reviewer must confirm it."))
            if reported == "no":
                outs.append((RETURN if act(conf) else FLAG, "Visible observation not recorded by the contractor: "
                                                             "incomplete condition reporting."))
            if correction_task and not critical:
                if after == "still_present":
                    outs.append((RETURN if act(conf) else FLAG, "The observation remains after the work."))
                elif after in ("not_shown_after", "no_after_photos"):
                    outs.append((REQUEST if act(conf) else FLAG, "No later photo shows this place: additional "
                                                                  "evidence of correction required."))
            if not outs:
                outs.append((NONE, "Recorded; corrected or reported."))
            order = fc.outcome_order + [FLAG, NONE]
            out, why = sorted(outs, key=lambda x: order.index(x[0]) if x[0] in order else len(order))[0]
            desc = f"{o.get('type', '').replace('_', ' ')}: {o.get('description', '')}".strip(": ")
            follow = {HOLD: _FOLLOW[HOLD],
                      HUMAN: "Reviewer to confirm; if confirmed, hold quality approval and refer to the specialist.",
                      RETURN: ("Record this observation in the condition answers and rectify it, or justify why "
                               "it is outside the task scope." if reported == "no" else
                               "Rectify, or justify why it is outside the task scope, and resubmit after-photos."),
                      REQUEST: "Provide a later photo of the same place showing the correction."}.get(out, "")
            F.add("condition", out, component=o.get("component", ""), side=o.get("side", ""),
                  comparison={"yes": "reported", "no": "not_reported", "unclear": "unclear"}.get(reported, reported),
                  observation=f"{desc}. {why} After the work: {after.replace('_', ' ') or 'unknown'}.",
                  image=o.get("image", ""), bbox=o.get("bbox_2d"), confidence=conf,
                  limits=o.get("visibility_limits", ""), risk="critical" if critical else "defect",
                  follow_up=follow, source="model")

    # Approval gates (framework section 7).
    def gate(gid, text, passed, detail=""):
        status = ("not_checked" if disk and gid in ("G1_components_documented", "G3_no_unresolved_hazard")
                  else "pending" if passed is None else "pass" if passed else "fail")
        return {"gate": gid, "text": text, "passed": passed, "status": status, "detail": detail}
    meter_q = next((r for r in qresults if r.qid == "meter_number_match"), None)
    meter_ok = (meter_q is not None and meter_q.result == "pass") or \
        ev["checks"]["meter"]["replacement"].get("status") == "confirmed"
    meter_pending = meter_q is not None and meter_q.result == "pending"
    crit_open = [o for o in model.get("observations", []) if o.get("type") in CRITICAL_TYPES and unresolved(o)] \
        if model_done else []
    flagged_measure = [f["form_ref"]["question"] if f["form_ref"] else f["observation"][:60]
                       for f in F.items if f["comparison_result"] == "not_verifiable"]
    not_checked = "Not checked by code (on-disk mode): needs a look at the photos."
    gates = [
        gate("G1_components_documented", "No approval while a required component remains undocumented.",
             None if (gates_pending or disk) else not undocumented and not na,
             not_checked if disk else ", ".join(undocumented + [f"{n} (not applicable, needs review)" for n in na])),
        gate("G2_meter_identity", "No approval while a meter-identity discrepancy remains unresolved.",
             None if meter_pending else meter_ok,
             "" if meter_ok else (meter_q.evidence if meter_q is not None else "meter question not answered")),
        gate("G3_no_unresolved_hazard", "No approval while suspected burning, an exposed conductor or insulation "
                                        "damage remains unresolved.",
             None if (gates_pending or disk) else not crit_open,
             not_checked if disk else "; ".join(f"{o['type']} in {o.get('image', '?')}" for o in crit_open)),
        gate("G4_measurement_checks", "No measurement-dependent check is approved from ordinary photographs alone.",
             True, ("Recorded as not verifiable (flagged): " + "; ".join(flagged_measure)) if flagged_measure else ""),
        gate("G5_survey_form_approved", "The survey form for this task type is approved for automatic approval.",
             bool(definition.get("approved")) or cfg.questions.allow_approve_with_unapproved_definition,
             f"survey form '{definition.get('key', '?')}'"),
    ]

    # Outcome: worst finding, then the gates.
    order = fc.outcome_order
    rank = {o: i for i, o in enumerate(order)}
    acting = [f for f in F.items if f["outcome"] in rank and f["outcome"] != APPROVE]
    pending_q = [f for f in F.items if f["outcome"] == PENDING]
    worst = min((rank[f["outcome"]] for f in acting), default=rank[APPROVE])
    outcome = order[worst]
    reasons = [f["id"] for f in acting if rank[f["outcome"]] == worst]
    gate_map = {"G1_components_documented": REQUEST, "G2_meter_identity": HUMAN, "G3_no_unresolved_hazard": HUMAN,
                "G5_survey_form_approved": HUMAN}
    if outcome == APPROVE:
        failed = [g for g in gates if g["passed"] is False and g["gate"] in gate_map]
        if failed:
            outcome = min((gate_map[g["gate"]] for g in failed), key=lambda o: rank[o])
            reasons = [g["gate"] for g in failed if gate_map[g["gate"]] == outcome]
    final = model_done and not error and not pending_q
    if not final and outcome != order[0]:
        # The photo review could still add a worse finding: report the outcome as pending, keep what is known.
        provisional, outcome = outcome, PENDING
    else:
        provisional = outcome
    counts = {k: sum(1 for f in F.items if f["outcome"] == k) for k in order + [FLAG, PENDING]}
    dims = {
        "documentation_completeness": {
            "status": "not_checked" if disk else "pending" if gates_pending else
                      ("complete" if not undocumented and not na else "incomplete"),
            "undocumented_components": undocumented, "not_applicable_claimed": na},
        "answer_consistency": {k: sum(1 for f in F.items if f["dimension"] == "consistency"
                                      and f["comparison_result"] == k)
                               for k in ("consistent", "inconsistent", "inconsistent_unconfirmed",
                                         "insufficient_evidence", "not_recorded", "not_applicable",
                                         "not_verifiable", "not_checked", "pending")},
        "technical_condition": {
            "status": "not_checked" if disk else "pending" if gates_pending else ("hazard" if crit_open else "reviewed"),
            "observations": sum(1 for f in F.items if f["dimension"] == "condition"),
            "critical_unresolved": len(crit_open),
            "not_reported_by_contractor": sum(1 for f in F.items if f["dimension"] == "condition"
                                              and f["comparison_result"] == "not_reported")},
    }
    return {"outcome": outcome, "provisional_outcome": provisional, "outcome_final": bool(final),
            "outcome_reasons": reasons, "approval_gates": gates, "dimensions": dims, "findings": F.items,
            "counts": counts, "mode": "disk" if disk else "model",
            "model_review": "not_used" if disk else "done" if model_done else ("failed" if error else "pending")}
