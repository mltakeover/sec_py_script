"""End-to-end on the real sample ticket 33559518 (METER REPLACEMENT, 4 photos)."""
import asyncio
import shutil
from pathlib import Path

import pytest

from secqc.llm import MockBackend
from secqc.pipeline import preprocess, run_ticket

SAMPLE = Path(__file__).parent / "fixtures" / "33559518"


@pytest.fixture(scope="module")
def ev(tmp_path_factory):
    out = tmp_path_factory.mktemp("ev")
    return preprocess(SAMPLE, out, workers=1)


def test_watermark_and_identity(ev):
    c = ev["checks"]
    assert c["task"]["status"] == "PASS"
    assert c["request"]["status"] == "PASS"
    assert c["date"]["status"] == "PASS"
    assert c["location"]["status"] == "NOT_APPLIED"          # IFS has no LAT/LNG
    assert c["watermark"]["task_id"]["status"] == "CONFIRMED"
    assert c["meter"]["rule_id"] == "R2" and c["meter"]["physical_meter"] == "AES2320896633640"
    assert c["breaker"]["result"] == "match" and c["breaker"]["amps"] == 50


def test_replacement_not_shown(ev):
    rep = ev["checks"]["meter"]["replacement"]
    assert rep["claimed"] and rep["new_meter_reference"] == "ECC2420841180758" and rep["shown"] is False
    assert rep["status"] == "not_shown"
    q = {x["qid"]: x for x in ev["questions"]}
    assert q["action_taken"]["result"] == "fail" and q["action_taken"]["fail_class"] == "cannot_check"


def test_code_findings(ev):
    assert ev["checks"]["reading"]["status"] == "FAIL"          # 223940 entered, 23940 on display
    assert ev["checks"]["survey_photos"]["survey_photos_after_last_delivered"] == 3


def test_decision_refer(ev):
    assert ev["decision"]["decision"] == "refer"
    assert ev["decision"]["decision_rule"] == "D12"


def test_full_run_with_mock(tmp_path):
    ev = asyncio.run(run_ticket(SAMPLE, MockBackend(latency_s=(0.05, 0.01)), tmp_path, workers=1))
    assert ev["decision"]["decision"] == "refer"
    import json
    res = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    # a mock run is never final, and says so
    assert res["result_status"] == "simulated" and res["simulated"] is True and res["outcome_final"] is False
    assert res["outcome_summary"].startswith("SIMULATED RUN") and res["pending_checks"] == []
    assert res["schema_version"] == "secqc-result/2" and res["legacy"]["decision"] == "refer"
    # the replacement is not shown and no plate is visible: more evidence, never an approval
    assert res["outcome"] == "request_more_evidence"
    gates = {g["gate"]: g["passed"] for g in res["approval_gates"]}
    assert gates["G5_survey_form_approved"] is False             # METER REPLACEMENT form not yet approved
    assert gates["G4_measurement_checks"] is True
    flagged = [f for f in res["findings"] if f["comparison_result"] == "not_verifiable"]
    assert {f["form_ref"]["qid"] for f in flagged} == {"torque_wrench_picture", "lug_screw"}
    assert all(f["outcome"] == "flag" for f in flagged)
    assert res["rules"]["prompt"] == "judgment_v2" and len(res["rules"]["prompt_version"]) == 12


def test_loader_uses_block_position(tmp_path):
    """Other key names still load: first block = IFS record, second = questions and answers."""
    import json
    from secqc.ticket import load_ticket
    data = json.loads((SAMPLE / "input.json").read_text(encoding="utf-8"))
    renamed = {"ifs": data["ifs_record"], "inspection": data["question_&_answer_inspection_data"]}
    (tmp_path / "input.json").write_text(json.dumps(renamed, ensure_ascii=False), encoding="utf-8")
    t = load_ticket(tmp_path)
    assert t.ifs.task_id == "33559518" and "meter_number_match" in t.survey.answers
