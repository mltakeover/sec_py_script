"""SEC proposed AI-Based Quality Assurance framework (v0.4): findings, approval gates, outcomes, prompt v2."""
import copy
import json
from types import SimpleNamespace

from secqc.config import Config
from secqc.judgment import (COMPONENTS, PROMPT_VERSION, SCHEMA, SYSTEM_PROMPT, VIEWS, build_messages, load_prompt,
                            validate)
from secqc.llm import MockBackend
from secqc.outcome import evaluate
from secqc.pipeline import finish
from secqc.questions import QResult

from test_review_findings import IFS_METER, SAMPLE, _assemble, fake_photo

TICKET = SimpleNamespace(ifs=SimpleNamespace(sticker_task=False))
APPROVED = {"key": "METER MAINTENANCE", "approved": True}


def _ev(task_type="METER MAINTENANCE", meter_kind="direct"):
    return {"ifs": {"task_id": "1", "task_type": task_type, "category": "METER MAINTENANCE"},
            "survey_definition": {"key": task_type, "approved": True},
            "checks": {"meter_kind": meter_kind, "reading": {"status": "NOT_APPLIED"},
                       "meter": {"replacement": {}}}}


def _q(qid, result="pass", fail_class="", severity="red", answer="Good"):
    return QResult(qid, qid.replace("_", " "), severity, answer, "yes", result, fail_class, evidence="seen",
                   image_filename="a.jpg", original_answer=answer)


def _base_q():
    return [_q("meter_number_match", answer="Correct"), _q("box_status"), _q("meter_condition"),
            _q("breaker_condition"), _q("lug_screw", "not_verifiable", severity="yellow", answer="Done")]


def _model(**over):
    m = {"components": [{"component": c, "coverage": "clear", "side_basis": "cable_routing", "images": ["a.jpg"],
                         "limits": "", "na_reason": ""} for c in COMPONENTS],
         "evidence_views": [{"view": v, "covered": "clear", "images": ["a.jpg"]} for v in VIEWS],
         "connections": [], "observations": [], "tightening": {}}
    m.update(over)
    return m


def _obs(type_="crack", component="meter_box", conf="high", reported="no", after="still_present", **kw):
    o = {"component": component, "side": "not_relevant", "type": type_, "description": f"{type_} seen",
         "image": "a.jpg", "bbox_2d": [600, 100, 900, 300], "confidence": conf, "visibility_limits": "",
         "reported_by_contractor": reported, "after_status": after}
    o.update(kw)
    return o


def run(qs=None, model=None, ev=None, legacy=None, done=True, definition=APPROVED):
    return evaluate(ev or _ev(), qs if qs is not None else _base_q(), model if model is not None else _model(),
                    legacy or {"rules_true": []}, TICKET, Config(), definition, model_done=done)


def _set_comp(model, name, coverage, **kw):
    for c in model["components"]:
        if c["component"] == name:
            c.update(coverage=coverage, **kw)
    return model


# ---------------------------------------------------------------- outcomes
def test_clean_ticket_is_approved_and_tightening_only_flagged():
    fw = run()
    assert fw["outcome"] == "approve" and fw["outcome_final"] is True
    flags = [f for f in fw["findings"] if f["outcome"] == "flag"]
    assert [f["form_ref"]["qid"] for f in flags] == ["lug_screw"]
    g4 = next(g for g in fw["approval_gates"] if g["gate"] == "G4_measurement_checks")
    assert g4["passed"] is True and "lug screw" in g4["detail"]


def test_exposed_conductor_holds_even_when_everything_else_passes():
    fw = run(model=_model(observations=[_obs("exposed_conductor", "customer_cables", reported="yes")]))
    assert fw["outcome"] == "hold_suspected_hazard"
    gate = next(g for g in fw["approval_gates"] if g["gate"] == "G3_no_unresolved_hazard")
    assert gate["passed"] is False and "exposed_conductor" in gate["detail"]
    f = next(f for f in fw["findings"] if f["id"] in fw["outcome_reasons"])
    assert f["evidence"]["location"] == "upper right of the photo" and f["risk"] == "critical"


def test_hazard_below_confidence_threshold_goes_to_a_person():
    fw = run(model=_model(observations=[_obs("burn_mark", "utility_terminals", conf="medium", reported="yes")]))
    assert fw["outcome"] == "human_review"


def test_corrected_and_reported_hazard_does_not_block():
    fw = run(model=_model(observations=[_obs("charring", "utility_cables", reported="yes", after="corrected")]))
    assert fw["outcome"] == "approve"


def test_visible_defect_not_recorded_is_returned():
    fw = run(model=_model(observations=[_obs("crack", reported="no", after="not_applicable")]))
    assert fw["outcome"] == "return_for_correction"
    f = next(f for f in fw["findings"] if f["dimension"] == "condition")
    assert "incomplete condition reporting" in f["observation"] and f["comparison_result"] == "not_reported"
    # the same defect at low confidence is only flagged for the reviewer
    fw = run(model=_model(observations=[_obs("crack", conf="low", reported="no", after="not_applicable")]))
    assert fw["outcome"] == "approve" and fw["counts"]["flag"] >= 2


def test_required_component_not_documented_requests_evidence():
    fw = run(model=_set_comp(_model(), "utility_terminals", "not_shown"))
    assert fw["outcome"] == "request_more_evidence"
    g1 = next(g for g in fw["approval_gates"] if g["gate"] == "G1_components_documented")
    assert g1["passed"] is False and "utility_terminals" in g1["detail"]
    assert run(model=_set_comp(_model(), "customer_cables", "partial"))["outcome"] == "request_more_evidence"
    # earthing is "where applicable": not shown does not block
    assert run(model=_set_comp(_model(), "earthing", "not_shown"))["outcome"] == "approve"


def test_not_applicable_component_needs_a_reviewed_justification():
    fw = run(model=_set_comp(_model(), "circuit_breaker", "not_applicable", na_reason="no breaker fitted"))
    assert fw["outcome"] == "human_review"
    assert fw["dimensions"]["documentation_completeness"]["not_applicable_claimed"] == ["circuit_breaker"]


def test_component_the_review_left_out_is_not_silently_documented():
    m = _model()
    m["components"] = [c for c in m["components"] if c["component"] != "meter_box"]
    assert run(model=m)["outcome"] == "human_review"


def test_ct_meter_requires_current_transformers():
    m = _set_comp(_model(), "current_transformers", "not_shown")
    assert run(model=m)["outcome"] == "approve"                                 # direct meter: not required
    assert run(model=copy.deepcopy(m), ev=_ev(meter_kind="ct"))["outcome"] == "request_more_evidence"


def test_missing_required_view_requests_evidence():
    m = _model()
    m["evidence_views"] = [v for v in m["evidence_views"] if v["view"] != "exterior_overall"]
    assert run(model=m)["outcome"] == "request_more_evidence"


def test_after_photos_on_correction_tasks():
    still = [_obs("corrosion", reported="yes", after="still_present")]
    unseen = [_obs("corrosion", reported="yes", after="not_shown_after")]
    assert run(model=_model(observations=still))["outcome"] == "return_for_correction"
    assert run(model=_model(observations=unseen))["outcome"] == "request_more_evidence"
    # an inspection only reports: a reported defect that remains is not a failure of the task
    assert run(model=_model(observations=still), ev=_ev("METER INSPECTION"))["outcome"] == "approve"


def test_worst_finding_decides():
    obs = [_obs("cut_insulation", "customer_cables", reported="yes"), _obs("crack", reported="no")]
    m = _set_comp(_model(observations=obs), "utility_terminals", "not_shown")
    assert run(model=m)["outcome"] == "hold_suspected_hazard"
    legacy = {"rules_true": ["FOREIGN_PHOTOS"], "rule_details": {"FOREIGN_PHOTOS": "photo x shows task 9"}}
    m = _model(observations=[_obs("crack", reported="no")])
    assert run(model=m, legacy=legacy)["outcome"] == "human_review"
    assert run(model=m)["outcome"] == "return_for_correction"


def test_one_record_per_terminal_and_tightness_never_inferred():
    conns = [{"ref": "U1", "kind": "terminal", "side": "utility", "where": "breaker top left", "image": "a.jpg",
              "bbox_2d": [100, 100, 200, 200], "state": "no_visible_defect", "cables_at_terminal": 2},
             {"ref": "C1", "kind": "terminal", "side": "side_not_determined", "where": "breaker bottom left",
              "image": "a.jpg", "bbox_2d": [100, 700, 200, 800], "state": "no_visible_defect", "cables_at_terminal": 1}]
    fw = run(model=_model(connections=conns))
    recs = [f for f in fw["findings"] if f["observation"].startswith(("U1", "C1"))]
    assert len(recs) == 2 and fw["outcome"] == "approve"
    assert all("cannot be established from photographs" in f["observation"] for f in recs)
    assert "Side could not be determined" in recs[1]["observation"] and "2 cable(s) counted" in recs[0]["observation"]
    conns[0]["state"] = "not_clear"
    assert run(model=_model(connections=conns))["outcome"] == "request_more_evidence"


def test_unapproved_form_never_auto_approves():
    fw = run(definition={"key": "METER REPLACEMENT", "approved": False})
    assert fw["outcome"] == "human_review" and fw["outcome_reasons"] == ["G5_survey_form_approved"]


def test_outcome_is_pending_until_the_photo_review_has_run():
    fw = run(model={}, done=False)
    assert fw["outcome"] == "pending" and fw["provisional_outcome"] == "approve" and fw["outcome_final"] is False
    assert all(g["passed"] is None for g in fw["approval_gates"]
               if g["gate"] in ("G1_components_documented", "G3_no_unresolved_hazard"))


def test_yellow_question_failure_is_a_flag():
    qs = _base_q() + [_q("sticker_exists_box", "fail", "cannot_check", severity="yellow", answer="Yes")]
    fw = run(qs=qs)
    assert fw["outcome"] == "approve"
    f = next(f for f in fw["findings"] if (f["form_ref"] or {}).get("qid") == "sticker_exists_box")
    assert f["outcome"] == "flag" and f["comparison_result"] == "insufficient_evidence"


# ---------------------------------------------------------------- merge: comparison rules, originals, validation
def _survey(**changes):
    s = json.loads((SAMPLE / "input.json").read_text(encoding="utf-8"))["question_&_answer_inspection_data"]
    s.update(changes)
    return s


def _ready(tmp_path, survey):
    t, ev = _assemble(tmp_path, [fake_photo("a.jpg", [IFS_METER]), fake_photo("b.jpg", ptype="unknown")],
                      survey=survey)
    ev["model_request"] = {"photos": ["a.jpg", "b.jpg"], "coverage": {}, "insufficient_evidence": []}
    return t, ev


def _answer(ev, **over):
    photo = "Photo P1" if ev.get("model_request", {}).get("photo_ids") else "Photo 1: a.jpg"
    a = MockBackend()._answer([{"role": "user", "content": [
        {"type": "text", "text": " ".join(f"[qid:{q['qid']}]" for q in ev["for_model"]) + " " + photo}]}])
    a.update(over)
    return a


def test_good_box_with_visible_crack_is_inconsistent(tmp_path):
    t, ev = _ready(tmp_path, _survey(**{"حالة الصندوق": "جيد"}))
    out = finish(ev, t, _answer(ev, observations=[_obs("crack", reported="no", after="not_applicable")]))
    q = {x["qid"]: x for x in out["questions"]}
    assert q["box_status"]["result"] == "fail" and q["box_status"]["fail_class"] == "contradicted"
    assert q["box_status"]["image_filename"] == "a.jpg" and q["box_status"]["bbox_2d"] == [600, 100, 900, 300]
    assert out["framework"]["provisional_outcome"] == "return_for_correction"


def test_good_meter_with_charring_is_a_suspected_hazard(tmp_path):
    t, ev = _ready(tmp_path, _survey(**{"حالة العداد": "جيد"}))
    out = finish(ev, t, _answer(ev, observations=[_obs("charring", "meter", reported="no")]))
    q = {x["qid"]: x for x in out["questions"]}
    assert q["meter_condition"]["fail_class"] == "safety"
    assert out["framework"]["outcome"] == "hold_suspected_hazard"
    assert "D9" in out["decision"]["rules_true"]                       # the legacy table agrees
    assert out["report"]["specialist_referrals"]


def test_original_answer_is_never_replaced(tmp_path):
    t, ev = _ready(tmp_path, _survey())
    raw = "تم استبدال العداد ولا يحتاج إلى صيانة"
    out = finish(ev, t, _answer(ev, translations=[{"qid": "action_taken", "english": "Meter replaced; no "
                                                   "maintenance needed"}]))
    q = {x["qid"]: x for x in out["questions"]}
    assert q["action_taken"]["original_answer"] == raw and q["action_taken"]["answer"].startswith("Meter replaced")
    f = next(f for f in out["report"]["findings"] if (f["form_ref"] or {}).get("qid") == "action_taken")
    assert f["original_answer"] == raw


def test_observation_citing_unsupplied_photo_goes_to_review(tmp_path):
    t, ev = _ready(tmp_path, _survey())
    out = finish(ev, t, _answer(ev, observations=[_obs("crack", image="elsewhere.jpg")]))
    assert "MODEL_EVIDENCE_INVALID" in out["decision"]["rules_true"]
    assert out["framework"]["provisional_outcome"] in ("human_review", "hold_suspected_hazard")


def test_bad_bounding_box_is_dropped_with_a_warning():
    ev = {"model_request": {"photos": ["a.jpg"]}}
    a = validate(ev, {"observations": [_obs(bbox_2d=[500, 500, 400, 1200])], "components": []})
    assert a["observations"][0]["bbox_2d"] == [] and a["_validation_errors"] == []
    assert any("bounding box" in w for w in a["_validation_warnings"])


# ---------------------------------------------------------------- prompt v2
_ALLOWED = {"type", "properties", "required", "additionalProperties", "items", "enum"}


def _check_schema_keywords(node):
    if isinstance(node, dict):
        assert set(node) <= _ALLOWED, set(node) - _ALLOWED
        for k, v in node.items():
            if k == "properties":
                for sub in v.values():
                    _check_schema_keywords(sub)
            elif k == "items":
                _check_schema_keywords(v)


def _conforms(value, schema, path="$"):
    t = schema.get("type")
    py = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int}[t]
    assert isinstance(value, py) and not (t == "integer" and isinstance(value, bool)), f"{path}: not {t}"
    if "enum" in schema:
        assert value in schema["enum"], f"{path}: {value!r} not in enum"
    if t == "object":
        assert set(value) == set(schema["required"]) == set(schema["properties"]), f"{path}: keys differ"
        for k, v in value.items():
            _conforms(v, schema["properties"][k], f"{path}.{k}")
    if t == "array":
        for i, v in enumerate(value):
            _conforms(v, schema["items"], f"{path}[{i}]")


def test_schema_uses_only_widely_supported_keywords():
    _check_schema_keywords(SCHEMA)       # vLLM, SGLang and strict OpenAI mode all accept these


def test_mock_answer_follows_the_schema():
    _conforms(MockBackend()._answer([{"role": "user", "content": [{"type": "text", "text": "[qid:box_status] "
                                                                                           "Photo 1: a.jpg"}]}]),
              SCHEMA)


def test_prompt_files_load_and_are_versioned():
    text, schema, version = load_prompt()
    assert text == SYSTEM_PROMPT and schema == SCHEMA and version == PROMPT_VERSION and len(version) == 12
    for word in ("bbox_2d", "0 to 1000", "Side could not be determined", "never", "not acceptance limits",
                 "evidence_views", "connections", "observations", "components", "tightening"):
        assert word in SYSTEM_PROMPT, word


def test_every_distinct_photo_reaches_the_model_and_the_system_prompt_is_fixed(tmp_path):
    photos = [fake_photo(f"p{i}.jpg", [IFS_METER] if i == 0 else (), ptype="meter" if i == 0 else "unknown")
              for i in range(12)]
    t, ev = _assemble(tmp_path, photos)
    msgs = build_messages(ev)
    assert msgs[0]["content"] == SYSTEM_PROMPT                          # identical for every ticket: cacheable
    images = [p for p in msgs[1]["content"] if p["type"] == "image_url"]
    assert len(images) == 12 and ev["model_request"]["omitted"] == []
    text = msgs[1]["content"][0]["text"]
    assert "CONTRACTOR'S RECORD" in text and "original:" in text and "Required components" in text
    assert ev["model_request"]["prompt"] == {"id": "judgment_v2", "version": PROMPT_VERSION}
    assert ev["model_request"]["photo_ids"]["P1"] == "p0.jpg" and "Photo P12 (" in str(msgs[1]["content"])


def test_model_names_photos_by_short_ids(tmp_path):
    photos = [fake_photo("task_2554731022_370103_20260305070934.jpg", [IFS_METER]),
              fake_photo("task_2554731022_370103_20260305070940.jpg", ptype="unknown")]
    t, ev = _assemble(tmp_path, photos)
    msgs = build_messages(ev)
    labels = [p["text"] for p in msgs[1]["content"][1:] if p["type"] == "text"]
    assert labels[0].startswith("Photo P1 (") and not any(".jpg" in x for x in labels)
    ans = _answer(ev, observations=[_obs("crack", image="P2")])
    ans["components"][0]["images"] = ["P1", "P2"]
    out = finish(ev, t, ans)
    assert "MODEL_EVIDENCE_INVALID" not in out["decision"]["rules_true"]
    f = next(f for f in out["report"]["findings"] if f["dimension"] == "condition")
    assert f["evidence"]["image"] == photos[1]["file"]
    q = next(x for x in out["questions"] if x["qid"] == "box_picture")
    assert q["image_filename"] == photos[0]["file"]
    # an ID that was never given is an error, not a guess
    out2 = finish(copy.deepcopy(ev), t, _answer(ev, observations=[_obs("crack", image="P9")]))
    assert "MODEL_EVIDENCE_INVALID" in out2["decision"]["rules_true"]
