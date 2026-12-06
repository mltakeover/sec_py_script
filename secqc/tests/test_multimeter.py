"""Four-meter box logic, using photo records built by hand (no images needed)."""
import copy
from pathlib import Path

from secqc.checks import breaker_check, meter_check, watermark_consensus
from secqc.ticket import load_ticket
from secqc.textparse import TextCandidates
from dataclasses import asdict

SAMPLE = Path(__file__).parent / "fixtures" / "33559518"
IFS_METER = "AES2320896633640"
NEIGHBOURS = ["AES2320896633657", "AES2320896633664", "AES2320896633671"]


def photo(name, serials=(), amps=(), wm_meter=IFS_METER, ptype="meter"):
    c = TextCandidates()
    c.serials = [{"serial": s, "context": "label", "text": s} for s in serials]
    c.breaker_amps = [{"amps": a, "strength": "rated_in", "text": f"In={a}A"} for a in amps]
    c.breaker_words = bool(amps)
    return {"file": name, "ok": True, "photo_type": ptype, "candidates": asdict(c), "barcodes": [],
            "quality": {"blurry": False, "dark": False},
            "watermark": {"task_id": "33559518", "meter_no": wm_meter, "date_iso": "2026-03-05", "time": "07:09",
                          "readable": True, "lat": None, "lng": None, "request_id": ""}}


def ticket():
    t = load_ticket(SAMPLE)
    t = copy.deepcopy(t)
    t.survey.extras.pop("new_meter_number", None)
    t.survey.answers.pop("action_taken", None)
    return t


def test_ifs_meter_among_four():
    photos = [photo("a.jpg", [NEIGHBOURS[0], IFS_METER]), photo("b.jpg", NEIGHBOURS[1:])]
    m = meter_check(ticket(), photos, watermark_consensus(photos))
    assert m["rule_id"] == "R2" and m["physical_meter"] == IFS_METER
    assert sorted(m["neighbour_serials"]) == sorted(NEIGHBOURS)
    assert m["meters_identified"] == 4


def test_ifs_label_unread_never_rejects():
    # only the neighbours' labels were read: the IFS meter may be the unread one -> R0, asks the model
    photos = [photo("a.jpg", NEIGHBOURS)]
    m = meter_check(ticket(), photos, watermark_consensus(photos))
    assert m["rule_id"] == "R0" and m["status"] == "NEEDS_MANUAL_REVIEW" and m["pending_model"]


def test_several_breakers_go_to_model():
    t = ticket()
    photos = [photo("a.jpg", [IFS_METER]), photo("brk.jpg", amps=[50, 63, 50, 100], ptype="breaker")]
    m = meter_check(t, photos, watermark_consensus(photos))
    b = breaker_check(t, photos, m)
    assert b["status"] == "CANDIDATE" and b["result"] == "several_ratings"
