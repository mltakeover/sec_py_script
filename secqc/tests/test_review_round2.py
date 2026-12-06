"""Regression tests for the second review (P0/P1 findings). Each reproduces the reported failure."""
import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from secqc.catalogue import definition_for, parse_answer
from secqc.pipeline import finish, preprocess
from secqc.ticket import load_ticket

from test_review_findings import IFS_METER, NEW_METER, PHOTOS, SAMPLE, _assemble, fake_photo, make_ticket

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- P0: SEC image_name rows, row validation, counts
def test_image_name_rows_are_recognised(tmp_path):
    d = make_ticket(tmp_path, ifs_extra={"images": [{"image_name": PHOTOS[0]}, {"image_name": PHOTOS[1]}],
                                         "total_images": "2"}, photos=PHOTOS[:2])
    m = load_ticket(d).manifest
    assert m.source == "ifs" and m.listed == PHOTOS[:2] and m.complete and m.declared_total == 2


def test_declared_total_not_met_is_incomplete(tmp_path):
    d = make_ticket(tmp_path, ifs_extra={"images": [{"image_name": PHOTOS[0]}], "total_images": 2}, photos=PHOTOS[:1])
    m = load_ticket(d).manifest
    assert not m.complete and any("declares 2" in x for x in m.count_problems)
    ev = preprocess(d, tmp_path / "o", workers=1)
    assert ev["decision"]["decision_rule"] == "INPUT_INCOMPLETE"


def test_unreadable_rows_are_reported_not_dropped(tmp_path):
    rows = [{"image_name": PHOTOS[0]}, {"caption": "meter"}, {"image_name": "notes.txt"}]
    d = make_ticket(tmp_path, ifs_extra={"images": rows}, photos=PHOTOS[:1])
    m = load_ticket(d).manifest
    assert m.rows == 3 and [r["row"] for r in m.invalid_rows] == [1, 2] and not m.complete


def test_unknown_list_key_with_image_rows_is_found(tmp_path):
    d = make_ticket(tmp_path, ifs_extra={"task_attachment_details": [{"IMAGE_NAME": PHOTOS[0]}]}, photos=PHOTOS[:2])
    m = load_ticket(d).manifest
    assert m.source == "ifs" and m.list_key.endswith("task_attachment_details") and m.extra == [PHOTOS[1]]


def test_duplicate_rows_are_processed_once(tmp_path):
    d = make_ticket(tmp_path, ifs_extra={"images": [{"image_name": PHOTOS[0]}, {"image_name": PHOTOS[0]}]},
                    photos=PHOTOS[:1])
    t = load_ticket(d)
    assert [p.name for p in t.photos] == [PHOTOS[0]] and t.manifest.duplicate_rows == [PHOTOS[0]]
    assert not t.manifest.complete


# ---------------------------------------------------------------- P0: "Yes, reachable" confirmed must not reject
def _reachable_case(tmp_path, answer):
    survey = json.loads((SAMPLE / "input.json").read_text(encoding="utf-8"))["question_&_answer_inspection_data"]
    survey["هل يمكن الوصول للعداد"] = answer
    t, ev = _assemble(tmp_path, [fake_photo("a.jpg", task="33559518", ptype="unknown")], survey=survey)
    q = {x["qid"]: x for x in ev["questions"]}
    assert q["meter_reachable"]["result"] == "pending"      # no meter label read, so the model is asked
    ev["model_request"] = {"photos": ["a.jpg"], "coverage": {}, "insufficient_evidence": []}
    return t, ev


@pytest.mark.parametrize("answer,model,expect_class,expect_rule", [
    ("نعم - يمكن الوصول للعداد", "pass", "", None),             # Yes + confirmed -> pass
    ("نعم - يمكن الوصول للعداد", "fail", "contradicted", "D10"),  # Yes but blocked -> refer
    ("لا - يوجد عائق", "pass", "reject_unreachable", "D7"),       # No + photos agree -> reject
    ("لا - يوجد عائق", "fail", "contradicted_unreachable", "D7B"),  # No but work shown -> refer
])
def test_reachability_branches_on_the_answer(tmp_path, answer, model, expect_class, expect_rule):
    t, ev = _reachable_case(tmp_path, answer)
    ans = {"questions": [{"qid": "meter_reachable", "result": model, "fail_kind": "contradicted" if model == "fail" else "",
                          "evidence": "seen", "image": "a.jpg"}]}
    out = finish(ev, t, ans)
    q = {x["qid"]: x for x in out["questions"]}
    assert q["meter_reachable"]["fail_class"] == expect_class
    if expect_rule is None:
        assert q["meter_reachable"]["result"] == "pass"
        assert "D7" not in out["decision"]["rules_true"]
    else:
        assert expect_rule in out["decision"]["rules_true"]


# ---------------------------------------------------------------- P0: mock never silent, never final
def test_cli_never_falls_back_to_the_mock(tmp_path):
    """run/batch without a model are on-disk checks (tests/test_disk_mode.py), never a silent mock;
    the capacity test of a model endpoint still needs --endpoint or an explicit --mock."""
    from secqc.cli import main
    ev_path = tmp_path / "evidence.json"
    preprocess(SAMPLE, tmp_path, workers=1)
    with pytest.raises(SystemExit) as e:
        main(["bench-model", str(ev_path), "--tickets", "1"])
    assert "--mock" in str(e.value)


def test_simulated_result_is_never_final(tmp_path):
    from secqc.config import Config
    from secqc.decision import decide
    from secqc.questions import QResult
    t, ev = _assemble(tmp_path, [fake_photo("a.jpg", [IFS_METER])])
    out = finish(copy.deepcopy(ev), t, {}, backend_info={"name": "MockBackend", "simulated": True})
    assert out["report"]["result_status"] == "simulated" and out["report"]["outcome_final"] is False
    assert out["report"]["simulated"] is True and out["report"]["outcome_summary"].startswith("SIMULATED RUN")
    assert out["report"]["legacy"]["decision_final"] is False


# ---------------------------------------------------------------- P0: corroboration needs distinct sources and a tie
def test_same_picture_twice_is_one_source(tmp_path):
    same = dict(sha256="ab" * 32, dhash="1" * 16)
    photos = [fake_photo("a.jpg", [IFS_METER], task="99887766", **same),
              fake_photo("a_copy.jpg", task="99887766", **same)]
    _, ev = _assemble(tmp_path, photos)
    assert ev["checks"]["task"]["verified"] is False
    assert "D2" not in ev["decision"]["rules_true"] and ev["decision"]["decision_rule"] == "D2U"


def test_one_ocr_breaker_reading_with_no_meter_never_rejects(tmp_path):
    p = fake_photo("brk.jpg", ptype="breaker")
    p["candidates"]["breaker_amps"] = [{"amps": 63, "strength": "rated_in", "text": "In=63A"}]
    p["candidates"]["breaker_words"] = True
    _, ev = _assemble(tmp_path, [p])
    assert ev["checks"]["meter"]["meters_identified"] == 0
    assert ev["checks"]["breaker"]["verified_for_reject"] is False
    assert "D6" not in ev["decision"]["rules_true"]
    q = {x["qid"]: x for x in ev["questions"]}
    assert q["breaker_match"]["result"] == "pending"


def test_model_breaker_mismatch_needs_identified_meter(tmp_path):
    p = fake_photo("brk.jpg", ptype="breaker")
    p["candidates"]["breaker_amps"] = [{"amps": 63, "strength": "rated_in", "text": "In=63A"}]
    t, ev = _assemble(tmp_path, [p])
    ev["model_request"] = {"photos": ["brk.jpg"], "coverage": {}, "insufficient_evidence": []}
    ans = {"questions": [], "breaker_amps": [{"amps": 63, "image": "brk.jpg", "ifs_meter_breaker": True}],
           "meter_labels": []}
    out = finish(ev, t, ans)
    assert "D6" not in out["decision"]["rules_true"]


# ---------------------------------------------------------------- P1: replacement needs its own structured evidence
def _replacement_ev(tmp_path):
    photos = [fake_photo("task_1_2_20260305070900.jpg", barcodes=[IFS_METER]),
              fake_photo("task_1_2_20260305072000.jpg", barcodes=[NEW_METER], time="07:20"),
              fake_photo("task_1_2_20260305072500.jpg", ptype="unknown", time="07:25")]
    t, ev = _assemble(tmp_path, photos)
    assert ev["checks"]["meter"]["replacement"]["status"] == "pending_position_check"
    ev["model_request"] = {"photos": [p["file"] for p in photos], "coverage": {}, "insufficient_evidence": []}
    return t, ev


def test_generic_action_pass_on_third_photo_does_not_confirm(tmp_path):
    t, ev = _replacement_ev(tmp_path)
    ans = {"questions": [{"qid": "action_taken", "result": "pass", "fail_kind": "", "evidence": "work done",
                          "image": "task_1_2_20260305072500.jpg"}],
           "replacement_position": {"old_image": "", "new_image": "", "same_position": "", "evidence": ""}}
    out = finish(ev, t, ans)
    rep = out["checks"]["meter"]["replacement"]
    assert rep["shown"] is False and rep["status"] == "position_not_confirmed"
    q = {x["qid"]: x for x in out["questions"]}
    assert q["action_taken"]["result"] == "fail" and q["action_taken"]["fail_class"] == "cannot_check"


def test_wrong_photos_in_replacement_answer_do_not_confirm(tmp_path):
    t, ev = _replacement_ev(tmp_path)
    ans = {"questions": [], "replacement_position": {
        "old_image": "task_1_2_20260305070900.jpg", "new_image": "task_1_2_20260305072500.jpg",
        "same_position": "yes", "evidence": "same compartment"}}
    assert finish(ev, t, ans)["checks"]["meter"]["replacement"]["shown"] is False


def test_structured_replacement_answer_confirms(tmp_path):
    t, ev = _replacement_ev(tmp_path)
    ans = {"questions": [{"qid": "action_taken", "result": "pass", "fail_kind": "", "evidence": "terminals tight",
                          "image": "task_1_2_20260305072000.jpg"}],
           "replacement_position": {"old_image": "task_1_2_20260305070900.jpg",
                                    "new_image": "task_1_2_20260305072000.jpg", "same_position": "yes",
                                    "evidence": "same left compartment, same mounting rail"}}
    out = finish(ev, t, ans)
    assert out["checks"]["meter"]["replacement"]["shown"] is True
    assert {x["qid"]: x for x in out["questions"]}["action_taken"]["result"] == "pass"


# ---------------------------------------------------------------- P1: definitions need explicit mapping; wheel
def test_unmapped_task_type_does_not_inherit_category_approval():
    d = definition_for("METER INSPECTION", "METER MAINTENANCE")
    assert d["approved"] is False and d["key"] == "METER INSPECTION"
    assert definition_for("", "METER MAINTENANCE")["approved"] is False
    assert definition_for("METER MAINTENANCE", "METER MAINTENANCE")["approved"] is True
    assert definition_for("METER REPLACEMENT", "METER MAINTENANCE")["approved"] is False


def test_clean_wheel_install_ships_definitions(tmp_path):
    wheels, venv = tmp_path / "w", tmp_path / "venv"
    import importlib.util
    # Without setuptools in this environment, let pip build in an isolated environment instead.
    iso = [] if importlib.util.find_spec("setuptools") is None else ["--no-build-isolation"]
    import shutil
    before = {p.name for p in ROOT.iterdir()}
    try:
        subprocess.run([sys.executable, "-m", "pip", "wheel", str(ROOT), "--no-deps", *iso, "-q",
                        "-w", str(wheels)], check=True)
    finally:
        # leave the checkout as it was: remove only what this build created (build/, *.egg-info)
        for p in ROOT.iterdir():
            if p.name not in before and (p.name == "build" or p.name.endswith(".egg-info")):
                shutil.rmtree(p, ignore_errors=True)
    whl = next(wheels.glob("secqc-*.whl"))
    import zipfile
    names = zipfile.ZipFile(whl).namelist()
    assert "secqc/survey_definitions.json" in names
    assert "secqc/prompts/judgment_v2.md" in names and "secqc/prompts/judgment_v2.schema.json" in names
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(venv)], check=True)
    # Windows puts the environment's Python in Scripts\python.exe, Mac/Linux in bin/python
    candidates = [venv / "Scripts" / "python.exe", venv / "bin" / "python", venv / "bin" / "python3"]
    py = next((c for c in candidates if c.exists()), None)
    assert py is not None, f"no Python found in the test environment; it contains: {sorted(x.name for x in venv.iterdir())}"
    subprocess.run([str(py), "-m", "pip", "install", "--no-deps", "-q", str(whl)], check=True)
    out = subprocess.run([str(py), "-c", "import secqc.catalogue as c, secqc.judgment as j, json; "
                          "d=c.definition_for('METER MAINTENANCE','METER MAINTENANCE'); "
                          "print(json.dumps([c._DEF_PATH.exists(), str(c._DEF_PATH), d['approved'], "
                          "str(j.PROMPT_DIR), j.PROMPT_VERSION]))"],
                         cwd=str(tmp_path), capture_output=True, text=True, check=True)
    exists, path, approved, prompt_dir, prompt_version = json.loads(out.stdout)
    assert exists and str(venv) in path and approved is True
    from secqc.judgment import PROMPT_VERSION
    assert str(venv) in prompt_dir and prompt_version == PROMPT_VERSION      # the installed prompt is this one
