"""Regression tests for the five review findings (manifest, false approve/reject, replacement,
model evidence, provisional results). Each test reproduces the reported failure."""
import asyncio
import copy
import json
import shutil
from dataclasses import asdict
from pathlib import Path

import pytest

from secqc.catalogue import definition_for
from secqc.checks import run_checks
from secqc.config import Config
from secqc.decision import decide
from secqc.config import ModelConfig
from secqc.judgment import plan_photos
from secqc.llm import MockBackend, ModelError
from secqc.pipeline import assemble, finish, preprocess, run_ticket
from secqc.questions import QResult, settle_questions
from secqc.textparse import TextCandidates
from secqc.ticket import load_ticket

SAMPLE = Path(__file__).parent / "fixtures" / "33559518"
IFS_METER = "AES2320896633640"
NEW_METER = "ECC2420841180758"
PHOTOS = sorted(p.name for p in SAMPLE.glob("*.jpg"))


def make_ticket(tmp_path, ifs_extra=None, survey=None, photos=PHOTOS, extra_files=(), drop_survey_keys=()):
    data = json.loads((SAMPLE / "input.json").read_text(encoding="utf-8"))
    data["ifs_record"].update(ifs_extra or {})
    if survey is not None:
        data["question_&_answer_inspection_data"] = survey
    for k in drop_survey_keys:
        data["question_&_answer_inspection_data"].pop(k, None)
    for n in photos:
        shutil.copy(SAMPLE / n, tmp_path / n)
    for n in extra_files:
        shutil.copy(SAMPLE / PHOTOS[0], tmp_path / n)
    (tmp_path / "input.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def fake_photo(name, serials=(), barcodes=(), task="33559518", time="07:09", ptype="meter", dhash=None,
               sha256=None):
    import hashlib
    # distinct pictures by default; pass the same dhash/sha256 to model a duplicated photo
    dhash = dhash or hashlib.md5(name.encode()).hexdigest()[:16]
    sha256 = sha256 or hashlib.sha256(name.encode()).hexdigest()
    c = TextCandidates()
    c.serials = [{"serial": s, "context": "label", "text": s} for s in serials]
    return {"file": name, "ok": True, "photo_type": ptype, "candidates": asdict(c),
            "barcodes": [{"text": b, "format": "Code128"} for b in barcodes],
            "quality": {"blurry": False, "dark": False, "blur": 500.0}, "dhash": dhash, "sha256": sha256, "exif": {},
            "model_copy": str(SAMPLE / PHOTOS[0]),
            "watermark": {"task_id": task, "request_id": "", "meter_no": IFS_METER if task else "",
                          "date_iso": "2026-03-05" if task else "", "time": time if task else "",
                          "readable": bool(task), "lat": None, "lng": None}}


# ---------------------------------------------------------------- 1. photo manifest
def test_manifest_decides_photo_set(tmp_path):
    listed = PHOTOS[:3] + ["task_missing_20260305071000.jpg"]
    d = make_ticket(tmp_path, ifs_extra={"images": [{"fileName": n} for n in listed]}, photos=PHOTOS[:3],
                    extra_files=["unlisted_20260305071500.jpg"])
    t = load_ticket(d)
    assert t.manifest.source == "ifs"
    assert t.manifest.missing == ["task_missing_20260305071000.jpg"]
    assert t.manifest.extra == ["unlisted_20260305071500.jpg"]
    assert [p.name for p in t.photos] == PHOTOS[:3]                 # the unlisted file is NOT processed
    ev = preprocess(d, tmp_path / "out", workers=1)
    assert ev["decision"]["decision_rule"] == "INPUT_INCOMPLETE" and ev["decision"]["decision"] == "refer"
    assert ev["report"]["input"]["missing"] == ["task_missing_20260305071000.jpg"]
    assert ev["report"]["input"]["extra_not_processed"] == ["unlisted_20260305071500.jpg"]


def test_manifest_checksum_mismatch(tmp_path):
    d = make_ticket(tmp_path, ifs_extra={"images": [{"fileName": PHOTOS[0], "sha256": "0" * 64}]}, photos=PHOTOS[:1])
    assert load_ticket(d).manifest.hash_mismatch == [PHOTOS[0]]


# ---------------------------------------------------------------- 2a. single unverified task id must not reject
def _assemble(tmp_path, photos, **kw):
    t = load_ticket(make_ticket(tmp_path, **kw))
    t.photos = t.photos[:len(photos)]
    return t, assemble(t, photos, tmp_path / "out")


def test_single_ocr_task_id_does_not_reject(tmp_path):
    photos = [fake_photo("a.jpg", [IFS_METER], task="99887766"), fake_photo("b.jpg", task="", ptype="breaker")]
    t, ev = _assemble(tmp_path, photos)
    assert ev["checks"]["task"]["status"] == "FAIL" and ev["checks"]["task"]["verified"] is False
    assert ev["decision"]["decision"] != "reject" and ev["decision"]["decision_rule"] == "D2U"
    assert ev["decision"]["decision_final"] is False and "task_id" in ev["decision"]["pending_verifications"]
    # model reads the same other number in that photo -> verified -> D2 reject
    ans = {"questions": [], "verifications": [{"vid": "task_id", "value": "99887766", "image": "a.jpg"}]}
    ev["model_request"] = {"photos": ["a.jpg", "b.jpg"], "coverage": {}, "insufficient_evidence": []}
    ev2 = finish(copy.deepcopy(ev), t, ans)
    assert ev2["decision"]["decision_rule"] == "D2" and ev2["decision"]["decision"] == "reject"
    # model reads the IFS number -> OCR was wrong -> no task failure
    ans = {"questions": [], "verifications": [{"vid": "task_id", "value": "33559518", "image": "a.jpg"}]}
    ev3 = finish(copy.deepcopy(ev), t, ans)
    assert "D2" not in ev3["decision"]["rules_true"] and "D2U" not in ev3["decision"]["rules_true"]


def test_two_photos_same_other_task_rejects(tmp_path):
    photos = [fake_photo("a.jpg", [IFS_METER], task="99887766"), fake_photo("b.jpg", task="99887766")]
    _, ev = _assemble(tmp_path, photos)
    assert ev["decision"]["decision_rule"] == "D2" and ev["decision"]["decision"] == "reject"


# ---------------------------------------------------------------- 2b. empty survey must not approve
def test_empty_survey_never_approves(tmp_path):
    photos = [fake_photo("a.jpg", [IFS_METER])]
    _, ev = _assemble(tmp_path, photos, survey={})
    assert ev["decision"]["decision"] != "approve"
    assert ev["decision"]["decision_rule"] == "D11"
    assert ev["report"]["actions_for_contractor"] == ["Submit the survey answers for this task."]


def test_unapproved_definition_blocks_approve(tmp_path):
    t = load_ticket(make_ticket(tmp_path))
    checks = {"location": {"status": "NOT_APPLIED"}, "task": {"status": "PASS"},
              "meter": {"status": "APPROVED"}, "watermark": {"photos_with_watermark": 1}, "date": {"status": "PASS"}}
    q = [QResult("meter_number_match", "x", "red", "Correct", "yes", "pass")]
    p = [fake_photo("a.jpg", [IFS_METER])]
    unapproved = decide(t, checks, q, {}, p, Config(), {"key": "METER REPLACEMENT", "approved": False})
    assert unapproved["decision"] == "refer" and unapproved["decision_rule"] == "DEFINITION_NOT_APPROVED"
    approved = decide(t, checks, q, {}, p, Config(), {"key": "METER MAINTENANCE", "approved": True})
    assert approved["decision"] == "approve" and approved["decision_rule"] == "D19"


def test_missing_required_question_is_unanswered(tmp_path):
    t = load_ticket(make_ticket(tmp_path, drop_survey_keys=["هل رقم الاشتراك مطابق؟", "هل رقم القاطع مطابق؟"]))
    d = definition_for(t.ifs.task_type, t.ifs.category)
    checks = run_checks(t, [fake_photo("a.jpg", [IFS_METER])])
    q = {r.qid: r for r in settle_questions(t, checks, Config(), d)}
    assert q["subscription_match"].result == "fail" and q["subscription_match"].fail_class == "unanswered"
    assert q["box_status"].result == "not_asked"            # not in the METER REPLACEMENT definition


# ---------------------------------------------------------------- 3. replacement evidence
def test_two_barcodes_same_untimed_photo_is_not_a_replacement(tmp_path):
    photos = [fake_photo("box.jpg", barcodes=[IFS_METER, NEW_METER], task="", ptype="meter")]
    _, ev = _assemble(tmp_path, photos)
    rep = ev["checks"]["meter"]["replacement"]
    assert rep["shown"] is False and rep["status"] == "ambiguous_same_photo"


def test_untimed_separate_photos_not_a_replacement(tmp_path):
    photos = [fake_photo("x.jpg", barcodes=[IFS_METER], task=""), fake_photo("y.jpg", barcodes=[NEW_METER], task="")]
    _, ev = _assemble(tmp_path, photos)
    assert ev["checks"]["meter"]["replacement"]["status"] == "unordered"


def test_ordered_replacement_still_needs_position_check(tmp_path):
    photos = [fake_photo("task_1_2_20260305070900.jpg", barcodes=[IFS_METER]),
              fake_photo("task_1_2_20260305072000.jpg", barcodes=[NEW_METER], time="07:20")]
    _, ev = _assemble(tmp_path, photos)
    rep = ev["checks"]["meter"]["replacement"]
    assert rep["status"] == "pending_position_check" and rep["shown"] is False
    q = {x["qid"]: x for x in ev["questions"]}
    assert q["action_taken"]["result"] == "pending"


def test_replacement_reference_conflict(tmp_path):
    photos = [fake_photo("a.jpg", barcodes=[IFS_METER])]
    _, ev = _assemble(tmp_path, photos, ifs_extra={"NEW_METER_NO": "ECC2420841180999"})
    assert ev["checks"]["meter"]["replacement"]["status"] == "reference_conflict"


# ---------------------------------------------------------------- 4. model evidence validation + selection
def _sample_ev(tmp_path):
    return preprocess(SAMPLE, tmp_path / "o", workers=1)


def test_unlinked_breaker_from_unsupplied_photo_is_not_rejection(tmp_path):
    ev = _sample_ev(tmp_path)
    t = load_ticket(SAMPLE)
    # force the breaker question to the model, as in a multi-meter box
    for q in ev["questions"]:
        if q["qid"] == "breaker_match":
            q.update({"result": "pending", "source": "model"})
    ev["model_request"] = {"photos": PHOTOS[:2], "coverage": {}, "insufficient_evidence": []}
    ans = {"questions": [], "breaker_amps": [{"amps": 63, "image": "not_supplied.jpg", "ifs_meter_breaker": False}]}
    out = finish(ev, t, ans)
    q = {x["qid"]: x for x in out["questions"]}
    assert q["breaker_match"]["fail_class"] not in ("reject_breaker",)
    assert "D6" not in out["decision"]["rules_true"]
    assert "MODEL_EVIDENCE_INVALID" in out["decision"]["rules_true"]
    assert out["decision"]["decision"] == "refer"


def test_linked_model_only_breaker_mismatch_is_unverified(tmp_path):
    ev = _sample_ev(tmp_path)
    t = load_ticket(SAMPLE)
    for q in ev["questions"]:
        if q["qid"] == "breaker_match":
            q.update({"result": "pending"})
    ev["model_request"] = {"photos": PHOTOS, "coverage": {}, "insufficient_evidence": []}
    ans = {"questions": [], "breaker_amps": [{"amps": 63, "image": PHOTOS[1], "ifs_meter_breaker": True}]}
    out = finish(ev, t, ans)
    assert "D6" not in out["decision"]["rules_true"] and "D6U" in out["decision"]["rules_true"]


def test_every_distinct_photo_is_sent():
    meters = [fake_photo(f"m{i:02d}.jpg", [IFS_METER]) for i in range(10)]
    context = fake_photo("box_outside.jpg", ptype="unknown", dhash="f" * 16)
    photos = meters[:5] + [context] + meters[5:]
    ev = {"photos": photos, "for_model": [{"qid": "box_material"}, {"qid": "meter_condition"}],
          "verifications": [], "checks": {"meter": {"replacement": {}}}}
    plan = plan_photos(ev, ModelConfig())
    assert [p["file"] for p in plan["send"]] == [p["file"] for p in photos]     # all 11, in time order
    assert plan["omitted"] == [] and plan["coverage"]["box_material"]["missing_views"] == []
    assert plan["image_tokens"] <= ModelConfig().image_token_budget


def test_photos_shrink_to_fit_the_budget_before_any_is_left_out():
    photos = [fake_photo(f"p{i:02d}.jpg") for i in range(40)]
    for p in photos:
        p["model_copy_size"] = [1280, 960]          # 40 x ~1,200 tokens = ~48k at full size: must shrink
    ev = {"photos": photos, "for_model": [], "verifications": [], "checks": {"meter": {"replacement": {}}}}
    plan = plan_photos(ev, ModelConfig())
    assert len(plan["send"]) == 40 and plan["omitted"] == []
    assert 640 <= plan["long_side"] < 1280 and plan["image_tokens"] <= 36000


def test_near_duplicates_are_sent_once():
    a = fake_photo("a.jpg", dhash="1" * 16)
    b = fake_photo("b.jpg", dhash="1" * 15 + "3")          # 1 bit away: the same picture
    c = fake_photo("c.jpg", dhash="f" * 16)
    ev = {"photos": [a, b, c], "for_model": [], "verifications": [], "checks": {"meter": {"replacement": {}}}}
    plan = plan_photos(ev, ModelConfig())
    assert [p["file"] for p in plan["send"]] == ["a.jpg", "c.jpg"]
    assert plan["duplicates"] == [{"file": "b.jpg", "duplicate_of": "a.jpg"}]


def test_omitted_view_is_recorded_when_budget_cannot_hold_it():
    photos = [fake_photo("m.jpg", [IFS_METER], dhash="1" * 16), fake_photo("b.jpg", ptype="breaker", dhash="2" * 16),
              fake_photo("c.jpg", ptype="unknown", dhash="3" * 16)]
    ev = {"photos": photos, "for_model": [{"qid": "box_material"}, {"qid": "meter_condition"}], "verifications": [],
          "checks": {"meter": {"replacement": {}}}}
    plan = plan_photos(ev, ModelConfig(image_token_budget=500))      # room for one photo at 640 px
    assert [p["file"] for p in plan["send"]] == ["m.jpg"] and plan["omitted"] == ["c.jpg", "b.jpg"]
    assert plan["coverage"]["meter_condition"]["missing_views"] == []
    assert plan["coverage"]["box_material"]["missing_views"] == ["context"]   # not asked; insufficient evidence


# ---------------------------------------------------------------- 5. provisional results are explicit
def test_preprocess_publishes_evidence_only(tmp_path):
    preprocess(SAMPLE, tmp_path, workers=1)
    assert (tmp_path / "evidence.json").exists() and not (tmp_path / "result.json").exists()


def test_failed_model_step_gives_provisional_result(tmp_path):
    class Broken:                     # a real (non-simulated) backend whose endpoint is down
        simulated = False

        async def complete(self, messages, schema=None):
            raise ModelError("endpoint down", retryable=True)

        async def close(self):
            pass
    ev = asyncio.run(run_ticket(SAMPLE, Broken(), tmp_path, workers=1))
    res = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert res["result_status"] == "provisional" and res["outcome_final"] is False
    assert res["legacy"]["decision_final"] is False and res["outcome"] == "pending"
    assert "endpoint down" in res["error"] and res["pending_checks"]


# ---------------------------------------------------------------- no photo list: the folder is the photo set
def test_foreign_photo_in_folder_is_flagged(tmp_path):
    photos = [fake_photo("task_2554731022_370103_20260305070934.jpg", [IFS_METER]),
              fake_photo("task_2554731022_370103_20260305070940.jpg"),
              fake_photo("task_9999999999_111111_20260301080000.jpg", task="41122334")]
    _, ev = _assemble(tmp_path, photos)
    m = ev["checks"]["membership"]
    assert [f["photo"] for f in m["foreign_by_watermark"]] == ["task_9999999999_111111_20260301080000.jpg"]
    assert m["name_id_reference"] == "2554731022_370103" and m["name_id_reference_source"] == "survey references"
    assert m["name_id_differs"] == ["task_9999999999_111111_20260301080000.jpg"]
    assert ev["decision"]["decision_rule"] == "FOREIGN_PHOTOS" and ev["decision"]["decision"] == "refer"


def test_one_digit_watermark_difference_is_a_misread_not_foreign(tmp_path):
    photos = [fake_photo("a.jpg", [IFS_METER]), fake_photo("b.jpg", task="33559510")]
    _, ev = _assemble(tmp_path, photos)
    m = ev["checks"]["membership"]
    assert m["foreign_by_watermark"] == [] and m["probable_ocr_misreads"][0]["photo"] == "b.jpg"
    assert "FOREIGN_PHOTOS" not in ev["decision"]["rules_true"]


def test_sample_folder_is_consistent(tmp_path):
    ev = preprocess(SAMPLE, tmp_path, workers=1)
    m = ev["checks"]["membership"]
    assert m["foreign_by_watermark"] == [] and m["name_id_differs"] == []
    assert m["name_id_reference"] == "2554731022_370103"
