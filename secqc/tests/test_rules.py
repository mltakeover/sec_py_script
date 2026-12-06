"""Unit tests for the deterministic rules (no photos, no OCR)."""
from secqc.arabic import digits_to_latin, norm_key
from secqc.catalogue import claims_in, map_survey, parse_answer
from secqc.checks import haversine_m, meter_rule, prompt_distance_m
from secqc.identity import compare_subscription, ifs_groupings, validate_serial
from secqc.textparse import find_serials, parse_equipment_lines, parse_watermark


# ---------------------------------------------------------------- serials
def test_valid_serial():
    i = validate_serial("AES2320896633640")
    assert i.valid and i.year == 2023 and i.device_code == "208" and i.ct_expected is False and i.max_breaker_a == 100


def test_invalid_serials():
    assert not validate_serial("AES1920896633640").valid          # year 2019
    assert not validate_serial("AES2320996633640").valid          # device code 209
    assert not validate_serial("AES232089663364").valid           # 15 characters
    assert not validate_serial("A1S2320896633640").valid          # digit in letters part


def test_find_serials_ocr_noise():
    assert find_serials("MeterID:AES2320896633640") == ["AES2320896633640"]
    assert find_serials("Meter ID: AES23208966336 40") == ["AES2320896633640"]
    assert find_serials("AES232O896633640") == ["AES2320896633640"]   # letter O read for zero
    assert find_serials("0896633640") == []                            # partial never counts


# ---------------------------------------------------------------- meter rules R0-R8
def test_meter_rules():
    I = "AES2320896633640"
    other = "ECC2420841180758"
    assert meter_rule(I, I, I, False) == ("R2", "APPROVED")
    assert meter_rule(I, None, I, False) == ("R7", "APPROVED")
    assert meter_rule(None, I, I, None) == ("R0", "NEEDS_MANUAL_REVIEW")
    assert meter_rule(other, other, I, False) == ("R3", "REJECTED")
    assert meter_rule(other, I, I, False) == ("R4", "REJECTED")
    assert meter_rule(I, other, I, False) == ("R5", "NEEDS_MANUAL_REVIEW")
    assert meter_rule(other, None, I, False) == ("R8", "REJECTED")
    # multi-meter box: another label unread -> R0, never a reject
    assert meter_rule(other, I, I, True) == ("R0", "NEEDS_MANUAL_REVIEW")
    assert meter_rule(other, I, I, None) == ("R0", "NEEDS_MANUAL_REVIEW")


# ---------------------------------------------------------------- subscription
def test_subscription_short_number():
    # <=10 digits: last 8 -> 3/2/3
    assert ifs_groupings("5503172846")[0]["groups"] == ["031", "72", "846"]
    assert compare_subscription("031/72/846", "5503172846", True).result == "match"
    assert compare_subscription("846/72/031", "5503172846", True).result == "match"      # reversed (handwritten)
    assert compare_subscription("٠٣١/٧٢/٨٤٦", "5503172846", False).result == "match"     # Arabic digits


def test_subscription_leading_zeros():
    assert compare_subscription("31/72/846", "03172846", True).result == "match"


def test_subscription_14_digits():
    # 14 digits: last 10 -> 2/2/6
    assert ifs_groupings("90155407918263")[0]["groups"] == ["54", "07", "918263"]
    assert compare_subscription("54/07/918263", "90155407918263", True).result == "match"
    # a 2-group plate means B = 00
    assert compare_subscription("54/918263", "90155400918263", True).result == "match"
    assert compare_subscription("54/918263", "90155407918263", True).result == "mismatch"


def test_subscription_mismatch_levels():
    r = compare_subscription("031/72/847", "5503172846", plate_certain=True)
    assert r.result == "mismatch" and r.reject_allowed
    r = compare_subscription("031/72/847", "5503172846", plate_certain=False)     # handwritten / unsure
    assert r.result == "mismatch" and not r.reject_allowed


def test_subscription_11_digits_never_reject():
    r = compare_subscription("481/22/907", "33160073034", plate_certain=True)
    assert r.result == "mismatch" and r.unusual_length and not r.reject_allowed
    # both groupings are tried for an unusual length
    assert compare_subscription("600/73/034", "33160073034", True).result == "match"


def test_not_a_plate():
    assert compare_subscription("000/000/000", "1234567890", True).result == "cannot_check"
    assert compare_subscription("123/456", "1234567890", True).result == "cannot_check"


# ---------------------------------------------------------------- watermark and text
def test_watermark_parse_glued_ocr():
    wm = parse_watermark(["TaskId33559518-RequestId44538773", "Meter No:AES2320896633640",
                          "Date:03/05/202607:09", "Location529.6397447900,43.5239143800"])
    assert wm.task_id == "33559518" and wm.request_id == "44538773"
    assert wm.meter_no == "AES2320896633640"
    assert wm.date_iso == "2026-03-05" and wm.time == "07:09"      # MM/DD/YYYY
    assert abs(wm.lat - 29.63974479) < 1e-6 and abs(wm.lng - 43.52391438) < 1e-6


def test_equipment_text():
    c = parse_equipment_lines(["50A", "In-50A,Ue-400V", "MF1", "100H", "10 (100)A,60HZ", "25kA AT 230V",
                               "SEC CONTRACTNO.4400013026", "3×230/400V", "50/60Hz", "012/34/567", "200/5",
                               "00023940kwh"])
    assert {a["amps"] for a in c.breaker_amps} == {50}
    assert c.meter_ratings[0]["max"] == 100
    assert [p["plate"] for p in c.plates] == ["012/34/567"]
    assert c.display_readings[0]["kwh"] == "00023940"
    assert any("contract" in e["why"] for e in c.excluded)


# ---------------------------------------------------------------- distance
def test_distances():
    a = (24.7136, 46.6753)
    b = (24.7137, 46.6754)
    hv = haversine_m(a, b)
    assert 10 < hv < 20
    assert prompt_distance_m(a, b) >= hv * 0.9


# ---------------------------------------------------------------- survey
def test_survey_mapping_variants():
    s = map_survey({"هل يوجد ملصق تحذيري  على صندوق العداد؟": "لا",      # double space
                    "رقم العداد -  جديد": "ECC2420841180758",
                    "رقم العداد": "AES2320896633640",
                    "هل رقم العداد مطابق؟": "مطابق",
                    "هل يمكن الوصول للعداد": "نعم - يمكن الوصول للعداد"}, "METER MAINTENANCE")
    assert s.answers["sticker_exists_box"].value == "No"
    assert s.answers["meter_number_match"].value == "Correct"
    assert s.answers["meter_reachable"].value == "Yes"
    assert s.extras["new_meter_number"] == "ECC2420841180758"
    assert s.extras["meter_number_entered"] == "AES2320896633640"


def test_answers():
    assert parse_answer("survey_result_2554731022_370103_20260305072506.jpg").attachment_time == "20260305072506"
    assert parse_answer("سيئ").value == "Bad"
    assert parse_answer("Answer skipped").kind == "empty"
    assert parse_answer("تم استبدال العداد ولا يحتاج إلى صيانة").kind == "free_text"
    assert set(claims_in("تم استبدال العداد ولا يحتاج إلى صيانة")) == {"meter_replaced", "no_maintenance_needed"}


def test_arabic_digits():
    assert digits_to_latin("٠١٢/٣٤") == "012/34"
    assert norm_key("هل يوجد ملصق تحذيري  على العداد؟") == norm_key("هل يوجد ملصق تحذيري على العداد")
