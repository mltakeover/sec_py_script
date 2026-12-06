"""On-disk mode (no model): every ticket ends final and is sorted into pass, fail or referral."""
import asyncio
import json
import shutil

from secqc.cli import main
from secqc.pipeline import finish, run_many
from secqc.config import Config

from test_review_findings import IFS_METER, SAMPLE, _assemble, fake_photo

# A complete METER MAINTENANCE survey (approved form): every question answered, nothing generic.
CLEAN_SURVEY = {
    "هل رقم العداد مطابق؟": "مطابق",
    "صورة مفتاح العزم": "survey_result_2554731022_370103_20260305072445.jpg",
    "مسمار مربط الشركة (قوة الشد 35)": "تم",
    "صورة للعداد": "survey_result_2554731022_370103_20260305072506.jpg",
    "صورة لكامل الصندوق من الخارج": "survey_result_2554731022_370103_20260305072454.jpg",
    "هل نسبة محول التيار مطابق؟": "مطابق",
    "هل تم تنظيف الموقع؟": "نعم",
    "هل يمكن الوصول للعداد": "نعم - يمكن الوصول للعداد",
    "هل رقم الاشتراك مطابق؟": "مطابق",
    "هل رقم القاطع مطابق؟": "مطابق",
    "هل مصدر التغذية صحيح؟": "نعم",
    "نوع الصندوق": "فايبر",
    "نوع صندوق العداد": "مفرد",
    "حالة الصندوق": "جيد",
    "حالة القاطع": "جيد",
    "حالة العداد": "جيد",
    "الاجراء المتخذ": "شد الاطراف وتنظيف الصندوق",
    "توجد ملاحظات": "تم شد اطراف القاطع وتنظيف الصندوق من الغبار",
    "محول التيار": "لا ينطبق",
    "هل تم وضع ملصق تحذيري على العداد؟": "نعم",
    "هل يوجد ملصق تحذيري على صندوق العداد؟": "نعم",
    "هل يوجد ملصق تحذيري على العداد؟": "نعم",
}
MAINTENANCE = {"TASK_TYPE": "METER MAINTENANCE", "activity": "METER MAINTENANCE"}


def _clean_photos():
    meter = fake_photo("task_1_2_20260305070934.jpg", [IFS_METER])
    meter["candidates"]["plates"] = [{"plate": "600/73/034", "text": "600/73/034"}]
    second = fake_photo("task_1_2_20260305070940.jpg", [IFS_METER], ptype="meter")
    second["candidates"]["plates"] = [{"plate": "600/73/034", "text": "600/73/034"}]
    brk = fake_photo("task_1_2_20260305070950.jpg", ptype="breaker")
    brk["candidates"]["breaker_amps"] = [{"amps": 50, "strength": "rated_in", "text": "In=50A"}]
    brk["candidates"]["breaker_words"] = True
    return [meter, second, brk]


def _disk(tmp_path, photos, survey=CLEAN_SURVEY, ifs=MAINTENANCE):
    t, ev = _assemble(tmp_path, photos, survey=survey, ifs_extra=ifs)
    return finish(ev, t, {}, disk=True)


def test_clean_ticket_passes_on_disk_and_lists_what_was_not_checked(tmp_path):
    out = _disk(tmp_path, _clean_photos())
    r = out["report"]
    assert r["mode"] == "disk" and r["result_status"] == "final" and r["simulated"] is False
    assert r["outcome"] == "approve", r["outcome_summary"]
    assert r["outcome_summary"].startswith("Passed every on-disk check")
    unchecked = {q["question"] for q in r["question_results"] if q["result"] == "not_checked"}
    assert {"Box Status", "Meter Condition", "Breaker Condition"} <= unchecked
    assert all(q in r["outcome_summary"] for q in ("Box Status", "Meter Condition"))
    gates = {g["gate"]: g["status"] for g in r["approval_gates"]}
    assert gates["G1_components_documented"] == "not_checked" and gates["G3_no_unresolved_hazard"] == "not_checked"
    assert r["backend"]["called"] is False


def test_unreadable_plate_goes_to_referral(tmp_path):
    photos = _clean_photos()
    for p in photos:
        p["candidates"]["plates"] = []
    r = _disk(tmp_path, photos)["report"]
    assert r["outcome"] == "request_more_evidence"
    q = {x["question"]: x for x in r["question_results"]}
    assert q["Is Subscription Number matching?"]["evidence"].startswith("Could not be confirmed on disk")
    assert "model" not in q["Is Subscription Number matching?"]["evidence"]


def test_unanswered_required_questions_fail(tmp_path):
    survey = {k: v for k, v in CLEAN_SURVEY.items() if k not in ("حالة الصندوق", "حالة القاطع")}
    r = _disk(tmp_path, _clean_photos(), survey)["report"]
    assert r["outcome"] == "return_for_correction", r["outcome_summary"]
    actions = " ".join(r["actions_for_contractor"])
    assert "Box Status" in actions and "Answer this question" in actions


def test_contractor_says_meter_number_wrong_fails(tmp_path):
    survey = {**CLEAN_SURVEY, "هل رقم العداد مطابق؟": "غير مطابق"}
    r = _disk(tmp_path, _clean_photos(), survey)["report"]
    assert r["outcome"] == "return_for_correction"


def test_meter_said_unreachable_is_referred_not_accepted(tmp_path):
    survey = {**CLEAN_SURVEY, "هل يمكن الوصول للعداد": "لا - يوجد عائق"}
    photos = [fake_photo("task_1_2_20260305070950.jpg", ptype="unknown")]
    out = _disk(tmp_path, photos, survey)
    q = {x["qid"]: x for x in out["questions"]}
    assert q["meter_reachable"]["result"] == "fail" and q["meter_reachable"]["fail_class"] == "cannot_check"
    assert out["report"]["outcome"] != "approve"


def test_one_ocr_task_number_is_referred_not_failed(tmp_path):
    photos = _clean_photos()
    photos[0]["watermark"]["task_id"] = "99887766"
    out = _disk(tmp_path, photos)
    assert out["report"]["outcome"] == "human_review"
    assert all(v["status"] == "done" for v in out["verifications"])


def test_sample_ticket_batch_sorts_on_disk(tmp_path):
    inbox = tmp_path / "tickets"
    shutil.copytree(SAMPLE, inbox / "33559518")
    main(["batch", str(inbox), "-o", str(tmp_path / "out"), "--sort-to", str(tmp_path / "sorted"), "--workers", "1"])
    dest = tmp_path / "sorted" / "referral" / "33559518"
    assert (dest / "result.json").exists() and (dest / "input.json").exists()
    res = json.loads((dest / "result.json").read_text(encoding="utf-8"))
    assert res["mode"] == "disk" and res["result_status"] == "final" and res["outcome"] == "request_more_evidence"
    summary = (dest / "summary.txt").read_text(encoding="utf-8")
    assert "Not checked by code" in summary and "not checked" in summary


def test_run_without_a_model_is_on_disk_not_mock(tmp_path):
    main(["run", str(SAMPLE), "-o", str(tmp_path / "o"), "--workers", "1"])
    res = json.loads((tmp_path / "o" / "result.json").read_text(encoding="utf-8"))
    assert res["mode"] == "disk" and res["simulated"] is False and res["backend"]["name"] == "none"
    assert not res["outcome_summary"].startswith("SIMULATED")


def test_run_many_without_backend(tmp_path):
    inbox = tmp_path / "tickets"
    shutil.copytree(SAMPLE, inbox / "A")
    out = asyncio.run(run_many([inbox / "A"], None, tmp_path / "out", Config(), workers=1,
                               sort_to=tmp_path / "sorted"))
    assert out[0]["report"]["mode"] == "disk" and (tmp_path / "sorted" / "referral" / "A").exists()


def test_other_meter_label_is_referred_not_failed(tmp_path):
    """Another meter's label read: on disk, code cannot rule out that the IFS meter sits unread next to it in
    a multi-meter box, so a person checks (the safeguard from the first review)."""
    photos = _clean_photos()
    for p in photos[:2]:
        p["candidates"]["serials"] = [{"serial": "AES2320896699999", "context": "label", "text": "AES2320896699999"}]
        p["watermark"]["meter_no"] = ""
    r = _disk(tmp_path, photos)["report"]
    assert r["outcome"] == "request_more_evidence" and "a person must check" in r["outcome_summary"]
