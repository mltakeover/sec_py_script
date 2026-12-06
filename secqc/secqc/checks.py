"""Ticket-level checks built from the per-photo records. All deterministic.

Status words used in the evidence file:
  CONFIRMED  - settled by code, no model needed
  CANDIDATE  - code found a value but it needs confirming (single photo, low confidence, ambiguity)
  NOT_FOUND  - code found nothing; the model is asked
"""
from __future__ import annotations

import math
import re
from collections import Counter

from .catalogue import claims_in
from .config import DEFAULT, METER_TYPE_MAP, Config
from .identity import compare_subscription, validate_serial
from .ticket import Ticket


# --------------------------------------------------------------------------- independent sources

def source_groups(photos: list[dict]) -> dict[str, int]:
    """file -> group id. Files with identical bytes (sha256) or near-identical pictures (dhash <= 4 bits)
    are ONE source: a photo listed twice, copied under another name, or shot twice counts once."""
    ok = [p for p in photos if p.get("ok")]
    parent = list(range(len(ok)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(ok)):
        for j in range(i + 1, len(ok)):
            a, b = ok[i], ok[j]
            same = a.get("sha256") and a.get("sha256") == b.get("sha256")
            if not same and a.get("dhash") and b.get("dhash"):
                try:
                    same = bin(int(a["dhash"], 16) ^ int(b["dhash"], 16)).count("1") <= 4
                except ValueError:
                    same = False
            if same:
                parent[find(i)] = find(j)
    return {p["file"]: find(i) for i, p in enumerate(ok)}


def distinct_sources(files, groups: dict[str, int]) -> int:
    return len({groups.get(f, f) for f in files})


# --------------------------------------------------------------------------- watermark

def _vote(values: list[str], sources: list | None = None) -> dict:
    """Majority value; votes count DISTINCT sources (a duplicated photo votes once)."""
    pairs = [(v, (sources[i] if sources else i)) for i, v in enumerate(values) if v]
    if not pairs:
        return {"value": "", "votes": 0, "readable": 0, "status": "NOT_FOUND"}
    by_val: dict[str, set] = {}
    for v, src in pairs:
        by_val.setdefault(v, set()).add(src)
    value = max(by_val, key=lambda v: len(by_val[v]))
    votes = len(by_val[value])
    total = len({src for _, src in pairs})
    status = "CONFIRMED" if votes >= 2 and votes / total >= 0.6 else "CANDIDATE"
    return {"value": value, "votes": votes, "readable": total, "status": status}


def watermark_consensus(photos: list[dict]) -> dict:
    groups = source_groups(photos)
    ok = [p for p in photos if p.get("ok")]
    wms = [p.get("watermark", {}) for p in ok]
    src = [groups[p["file"]] for p in ok]
    latlng = [f"{w['lat']:.5f},{w['lng']:.5f}" if w.get("lat") and w.get("lng") else "" for w in wms]
    out = {
        "task_id": _vote([w.get("task_id", "") for w in wms], src),
        "request_id": _vote([w.get("request_id", "") for w in wms], src),
        "meter_no": _vote([w.get("meter_no", "") for w in wms], src),
        "date": _vote([w.get("date_iso", "") for w in wms], src),
        "latlng": _vote(latlng, src),
        "photos_with_watermark": sum(1 for w in wms if w.get("readable")),
        "photos": len(wms),
        "distinct_sources": len(set(src)),
    }
    times = sorted(f"{w['date_iso']} {w['time']}" for w in wms if w.get("date_iso") and w.get("time"))
    out["first_time"], out["last_time"] = (times[0], times[-1]) if times else ("", "")
    # how far apart the photos were taken (all photos should come from one site)
    pts = [(w["lat"], w["lng"]) for w in wms if w.get("lat") and w.get("lng")]
    out["gps_spread_m"] = round(max((haversine_m(a, b) for a in pts for b in pts), default=0.0), 1)
    return out


# --------------------------------------------------------------------------- task / date / location

def task_check(ticket: Ticket, photos: list[dict]) -> dict:
    pairs = [(p["file"], p["watermark"]["task_id"]) for p in photos if p.get("ok") and p["watermark"].get("task_id")]
    ids = [t for _, t in pairs]
    if not ids:
        return {"status": "NOT_APPLIED", "reason": "no photo has a readable task number"}
    if ticket.ifs.task_id in ids:
        return {"status": "PASS", "matching_photos": ids.count(ticket.ifs.task_id), "of": len(ids)}
    other = Counter(ids).most_common(1)[0][0]
    groups = source_groups(photos)
    votes = distinct_sources([f for f, t in pairs if t == other], groups)
    # A reject needs verified evidence: at least two DISTINCT photos (not the same picture listed or
    # copied twice) showing the same other task number. One reading is only a lead for the model.
    return {"status": "FAIL", "verified": votes >= 2, "verified_by": "ocr_two_distinct_photos" if votes >= 2 else "",
            "watermark_task": other, "votes": votes, "of": len(ids),
            "photos": [f for f, t in pairs if t == other],
            "reason": f"photo watermark shows task {other}, IFS has {ticket.ifs.task_id}"}


def request_check(ticket: Ticket, wm: dict) -> dict:
    w = wm["request_id"]["value"]
    if not w or not ticket.ifs.request_id:
        return {"status": "NOT_APPLIED"}
    return {"status": "PASS" if w == ticket.ifs.request_id else "FAIL", "watermark": w, "ifs": ticket.ifs.request_id}


def date_check(ticket: Ticket, photos: list[dict]) -> dict:
    days = [p["watermark"]["date_iso"] for p in photos if p.get("ok") and p["watermark"].get("date_iso")]
    if not days or not ticket.ifs.work_day:
        return {"status": "NOT_APPLIED", "ifs_work_day": ticket.ifs.work_day, "source": ticket.ifs.work_day_source,
                "reason": "no readable photo date" if not days else "IFS has no work day"}
    status = "PASS" if ticket.ifs.work_day in days else "FAIL"
    return {"status": status, "ifs_work_day": ticket.ifs.work_day, "source": ticket.ifs.work_day_source,
            "photo_days": sorted(set(days))}


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = 6371008.8
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def prompt_distance_m(a, b, cfg: Config = DEFAULT) -> float:
    lat_m = abs(a[0] - b[0]) * cfg.location.lat_m_per_deg
    lng_m = abs(a[1] - b[1]) * cfg.location.lng_m_per_deg
    big, small = max(lat_m, lng_m), min(lat_m, lng_m)
    return big + small / 2


def location_check(ticket: Ticket, wm: dict, cfg: Config = DEFAULT) -> dict:
    if ticket.ifs.lat is None or ticket.ifs.lng is None:
        return {"status": "NOT_APPLIED", "reason": "IFS has no LAT/LNG"}
    if not wm["latlng"]["value"]:
        return {"status": "NOT_APPLIED", "reason": "no photo has a readable GPS location"}
    lat, lng = map(float, wm["latlng"]["value"].split(","))
    ifs = (ticket.ifs.lat, ticket.ifs.lng)
    hv, pr = haversine_m(ifs, (lat, lng)), prompt_distance_m(ifs, (lat, lng), cfg)
    d = hv if cfg.location.method == "haversine" else pr
    if d <= cfg.location.pass_m:
        status = "PASS"
    elif d <= cfg.location.near_m:
        status = "FAIL_NEAR"
    else:
        status = "FAIL_FAR"
    return {"status": status, "distance_m": round(d, 1), "haversine_m": round(hv, 1), "prompt_formula_m": round(pr, 1),
            "watermark": [lat, lng], "ifs": list(ifs), "gps_confirmed": wm["latlng"]["status"] == "CONFIRMED"}


# --------------------------------------------------------------------------- meter identity

def serial_sightings(photos: list[dict]) -> list[dict]:
    """Every full serial read from a meter label (barcode or printed text), with photo and time."""
    out = []
    for p in photos:
        if not p.get("ok"):
            continue
        for b in p.get("barcodes", []):
            t = (b.get("text") or "").strip().upper()
            if t and validate_serial(t).valid:
                out.append({"serial": t, "source": "barcode", "photo": p["file"], "time": _ptime(p)})
        for s in p["candidates"]["serials"]:
            out.append({"serial": s["serial"], "source": f"ocr_{s['context']}", "photo": p["file"], "time": _ptime(p)})
    return out


def _ptime(p: dict) -> str:
    w = p.get("watermark", {})
    return f"{w.get('date_iso', '')} {w.get('time', '')}".strip()


def meter_rule(P: str | None, W: str | None, I: str, other_meter_unread: bool | None) -> tuple[str, str]:
    """Prompt section 7. Returns (rule_id, status)."""
    eq = lambda a, b: bool(a) and bool(b) and a.upper() == b.upper()   # noqa: E731
    if not P:
        return "R0", "NEEDS_MANUAL_REVIEW"
    if not eq(P, I) and other_meter_unread is not False:
        return "R0", "NEEDS_MANUAL_REVIEW"
    if not validate_serial(P).valid:
        return "R1", "REJECTED"
    if W:
        if eq(P, W) and eq(P, I):
            return "R2", "APPROVED"
        if eq(P, W):
            return "R3", "REJECTED"
        if eq(W, I):
            return "R4", "REJECTED"
        if eq(P, I):
            return "R5", "NEEDS_MANUAL_REVIEW"
        return "R6", "REJECTED"
    return ("R7", "APPROVED") if eq(P, I) else ("R8", "REJECTED")


_RULE_CONF = {"R0": 0.30, "R1": 0.95, "R2": 0.98, "R3": 0.90, "R4": 0.90, "R5": 0.80, "R6": 0.90, "R7": 0.95, "R8": 0.90}


def meter_check(ticket: Ticket, photos: list[dict], wm: dict) -> dict:
    I = ticket.ifs.meter_no
    W = wm["meter_no"]["value"] or None
    sights = serial_sightings(photos)
    distinct = list(dict.fromkeys(s["serial"] for s in sights))
    counts = Counter(s["serial"] for s in sights)
    ifs_info = validate_serial(I)
    new_meter = agreed_new_meter(ticket)["value"]
    claims = claims_in(ticket.survey.answers["action_taken"].raw) if "action_taken" in ticket.survey.answers else []
    replacement_claimed = bool(new_meter) or "meter_replaced" in claims

    # Target: the IFS meter if its label was read; otherwise the most often read serial.
    P = I if I in counts else (counts.most_common(1)[0][0] if counts else None)
    neighbours = [s for s in distinct if s != P and s != new_meter]
    # Whether another meter in the box is unread cannot be known from text alone:
    #  P == I  -> irrelevant (meter confirmed);  otherwise ask the model (None = unknown).
    other_unread = False if (P and P == I) else None
    rule, status = meter_rule(P, W, I, other_unread)

    partial = []
    for p in photos:
        for d in p.get("candidates", {}).get("partial_serial_digits", []):
            if len(d) >= 8 and I.endswith(d) and d not in partial:
                partial.append(d)

    replacement = replacement_check(ticket, photos, sights, replacement_claimed)

    reason = _meter_reason(rule, P, W, I, distinct, partial)
    conf = _RULE_CONF[rule]
    return {
        "status": status, "rule_id": rule, "reason": reason,
        "physical_meter": P, "watermark_meter": W, "ifs_meter": I,
        "confirmed_by": sorted({s["source"] for s in sights if s["serial"] == P}),
        "confirmed_in_photos": sorted({s["photo"] for s in sights if s["serial"] == P}),
        "serials_read": distinct, "neighbour_serials": neighbours, "partial_ifs_tails": partial,
        "meters_identified": len([s for s in distinct if s != new_meter]) or (1 if P else 0),
        "other_meter_unread": other_unread,
        "ifs_format": ifs_info.to_dict(),
        "replacement": replacement,
        "confidence": conf,
        "pending_model": status == "NEEDS_MANUAL_REVIEW",
    }


def photo_time_key(p: dict) -> str:
    """Best available capture time: file-name seconds, else EXIF, else watermark minute. '' if none."""
    ft = re.search(r"(20\d{12})", p.get("file", ""))
    if ft:
        return ft.group(1)
    ex = (p.get("exif") or {}).get("datetime_original", "")
    if ex:
        return re.sub(r"\D", "", ex)[:14]
    w = p.get("watermark") or {}
    if w.get("date_iso") and w.get("time"):
        return re.sub(r"\D", "", w["date_iso"] + w["time"]) + "00"
    return ""


def agreed_new_meter(ticket: Ticket) -> dict:
    """The new-meter reference: IFS field when present, else the survey answer. A conflict is recorded."""
    ifs_new = ticket.ifs.new_meter_no
    survey_new = (ticket.survey.extras.get("new_meter_number") or "").strip().upper()
    if ifs_new and survey_new and ifs_new != survey_new:
        return {"value": ifs_new, "source": "ifs", "conflict": f"IFS has {ifs_new}, the survey says {survey_new}"}
    if ifs_new:
        return {"value": ifs_new, "source": "ifs", "conflict": ""}
    return {"value": survey_new, "source": "survey" if survey_new else "", "conflict": ""}


def replacement_check(ticket: Ticket, photos: list[dict], sights: list[dict], claimed: bool) -> dict:
    """A replacement is shown only when ALL hold:
      - the new serial equals the agreed reference (IFS, else survey) and is a valid serial;
      - old (IFS) and new serials are read in DIFFERENT photos, never together in one photo
        (two serials in one photo are more likely neighbouring meters);
      - every photo involved has a capture time, and the old meter is seen strictly before the new one;
      - the model confirms the new meter sits in the old meter's position (same installation).
    """
    I = ticket.ifs.meter_no
    ref = agreed_new_meter(ticket)
    new = ref["value"]
    out = {"claimed": claimed, "new_meter_reference": new, "reference_source": ref["source"],
           "reference_conflict": ref["conflict"], "new_meter_format_ok": validate_serial(new).valid if new else None}
    by_file = {p["file"]: p for p in photos if p.get("ok")}
    old_ph = sorted({s["photo"] for s in sights if s["serial"] == I})
    new_ph = sorted({s["photo"] for s in sights if new and s["serial"] == new})
    out.update({"old_meter_photos": old_ph, "new_meter_photos": new_ph,
                "old_meter_seen": bool(old_ph), "new_meter_seen": bool(new_ph)})
    if not claimed:
        out.update({"status": "not_claimed", "shown": False})
        return out

    def fail(status, why):
        out.update({"status": status, "shown": False, "reason": why})
        return out

    if ref["conflict"]:
        return fail("reference_conflict", ref["conflict"])
    if not new:
        return fail("no_reference", "no new meter number is given in IFS or the survey")
    if not out["new_meter_format_ok"]:
        return fail("bad_reference", f"the new meter number {new} is not a valid serial")
    if not new_ph:
        return fail("not_shown", f"no photo shows the new meter {new}")
    if not old_ph:
        return fail("old_not_shown", f"no photo shows the old meter {I}, so the change cannot be followed")
    both = sorted(set(old_ph) & set(new_ph))
    if both:
        return fail("ambiguous_same_photo", f"the old and new serials appear in the same photo ({both[0]}); "
                                            "they may be neighbouring meters")
    times = {f: photo_time_key(by_file[f]) for f in old_ph + new_ph if f in by_file}
    if not all(times.values()):
        return fail("unordered", "some of these photos have no capture time, so before and after cannot be told apart")
    if not min(times[f] for f in old_ph) < min(times[f] for f in new_ph):
        return fail("wrong_order", "the new meter is not seen after the old meter")
    out.update({"status": "pending_position_check", "shown": False,
                "reason": "old meter seen before the new one in separate photos; the model must confirm the "
                          "new meter is installed in the old meter's position",
                "position_check_photos": [old_ph[0], new_ph[0]]})
    return out


def _meter_reason(rule, P, W, I, distinct, partial) -> str:
    if rule == "R0" and not P:
        extra = f" Only part of the number ({partial[0]}) is visible, which does not count." if partial else ""
        return "No photo shows the meter label clearly enough to read every character." + extra
    if rule == "R0":
        return (f"The label read ({P}) is not the IFS meter ({I}); another meter in the box may be the IFS meter, "
                f"so the model must check the other labels.")
    if rule in ("R2", "R7"):
        return f"The meter label reads {P}, which matches IFS" + (" and the watermark." if W else ".")
    if rule == "R5":
        return f"The meter label reads {P} (matches IFS), but the watermark shows {W}."
    return f"The meter label reads {P}, but IFS has {I}" + (f" and the watermark shows {W}." if W else ".")


# --------------------------------------------------------------------------- subscription, breaker, readings

def subscription_check(ticket: Ticket, photos: list[dict]) -> dict:
    if not ticket.ifs.subs_nbr:
        return {"status": "CONFIRMED", "result": "cannot_check", "reason": "IFS has no subscription number"}
    plates = []
    for p in photos:
        if not p.get("ok"):
            continue
        conf_by_text = {ln["text"]: ln["conf"] for ln in p.get("ocr_lines", [])}
        for pl in p["candidates"]["plates"]:
            plates.append({"plate": pl["plate"], "photo": p["file"], "conf": conf_by_text.get(pl["text"], 0.0)})
    if not plates:
        return {"status": "NOT_FOUND", "result": "", "reason": "OCR found no printed plate; the model looks for "
                "handwritten or faint plates", "plates": []}
    groups = source_groups(photos)
    seen = Counter(pl["plate"] for pl in plates)
    results = []
    for plate in seen:
        best_conf = max(p["conf"] for p in plates if p["plate"] == plate)
        n = distinct_sources([p["photo"] for p in plates if p["plate"] == plate], groups)
        certain = n >= 2          # two DISTINCT photos; one reading, or one photo twice, is never enough
        r = compare_subscription(plate, ticket.ifs.subs_nbr, plate_certain=certain).to_dict()
        r.update({"photos": sorted({p["photo"] for p in plates if p["plate"] == plate}), "ocr_conf": best_conf})
        results.append(r)
    match = [r for r in results if r["result"] == "match"]
    if match:
        return {"status": "CONFIRMED", "result": "match", "plates": results, "reason": match[0]["reason"]}
    rej = [r for r in results if r["result"] == "mismatch" and r["reject_allowed"]]
    if rej and len(results) == 1:
        # Reading corroborated, but code cannot tell whose plate it is: the model must tie it to the
        # IFS meter's compartment before it can count as a reject.
        return {"status": "CANDIDATE", "result": "mismatch_corroborated", "plates": results, "reason": rej[0]["reason"]}
    return {"status": "CANDIDATE", "result": "mismatch_refer", "plates": results,
            "reason": "plates were read but none clearly matches IFS"}


def breaker_check(ticket: Ticket, photos: list[dict], meter: dict) -> dict:
    found = []
    for p in photos:
        if not p.get("ok"):
            continue
        is_breaker_photo = p.get("photo_type") == "breaker" or p["candidates"]["breaker_words"]
        for a in p["candidates"]["breaker_amps"]:
            if is_breaker_photo or a["strength"] == "rated_in":
                found.append({"amps": a["amps"], "strength": a["strength"], "photo": p["file"]})
    ifs_a = ticket.ifs.breaker_capacity
    dev = validate_serial(ticket.ifs.meter_no)
    max_a = dev.max_breaker_a
    entered = ticket.survey.extras.get("breaker_capacity_entered", "")
    base = {"ifs": ifs_a, "survey_entered": entered, "meter_max_a": max_a, "readings": found}
    if not found:
        return {**base, "status": "NOT_FOUND", "result": "", "reason": "no breaker rating read by OCR"}
    values = Counter(f["amps"] for f in found)
    if len(values) > 1:
        return {**base, "status": "CANDIDATE", "result": "several_ratings", "values": dict(values),
                "reason": "several breaker ratings read; the model must pick the IFS meter's breaker"}
    amps = next(iter(values))
    strong = any(f["strength"] == "rated_in" for f in found) or values[amps] >= 2
    if ifs_a is None:
        result = "no_ifs_value"
    elif amps == ifs_a:
        result = "match"
    else:
        result = "mismatch"
    over = max_a is not None and amps > max_a
    groups = source_groups(photos)
    n_src = distinct_sources([f["photo"] for f in found if f["amps"] == amps], groups)
    status = "CONFIRMED" if strong else "CANDIDATE"
    # Code cannot prove which meter a breaker feeds (a box can hold unread meters), so a code-only
    # mismatch is never reject-level: the model must tie the breaker to the IFS meter first.
    return {**base, "status": status, "result": result, "amps": amps, "above_meter_max": over,
            "distinct_sources": n_src, "linked_to_ifs_meter": False, "verified_for_reject": False,
            "reason": f"the breaker shows {amps}A" + (f", IFS has {ifs_a}A" if ifs_a is not None else "")}


def reading_check(ticket: Ticket, photos: list[dict]) -> dict:
    entered = re.sub(r"\D", "", ticket.survey.extras.get("meter_reading", "") or "")
    shown = []
    for p in photos:
        for r in p.get("candidates", {}).get("display_readings", []):
            v = re.sub(r"\D", "", r["kwh"].split(".")[0].split(",")[0])
            if v:
                shown.append({"kwh": int(v), "photo": p["file"]})
    if not entered or not shown:
        return {"status": "NOT_APPLIED", "entered": entered, "display": shown}
    disp = Counter(s["kwh"] for s in shown).most_common(1)[0][0]
    e = int(entered)
    ok = abs(e - disp) <= max(2, 0.005 * max(disp, 1))
    return {"status": "PASS" if ok else "FAIL", "entered": e, "display": disp,
            "photos": sorted({s["photo"] for s in shown if s["kwh"] == disp})}


def duplicate_photos(photos: list[dict], max_bits: int = 4) -> list[dict]:
    out = []
    ok = [p for p in photos if p.get("ok") and p.get("dhash")]
    for i in range(len(ok)):
        for j in range(i + 1, len(ok)):
            d = bin(int(ok[i]["dhash"], 16) ^ int(ok[j]["dhash"], 16)).count("1")
            if d <= max_bits:
                out.append({"a": ok[i]["file"], "b": ok[j]["file"], "dhash_bits": d})
    return out


def survey_photo_gap(ticket: Ticket, wm: dict) -> dict:
    """Survey answers that point to photos taken during the visit but not delivered."""
    refs = [(qid, a.attachment_time, a.raw) for qid, a in ticket.survey.answers.items() if a.kind == "attachment"]
    times = sorted(t for _, t, _ in refs if t)
    delivered = sorted(p.file_time for p in ticket.photos if p.file_time)
    after = [t for t in times if delivered and t > delivered[-1]]
    return {"survey_photo_refs": [{"question": q, "time": t, "file": r.strip()} for q, t, r in refs],
            "delivered_first": delivered[0] if delivered else "", "delivered_last": delivered[-1] if delivered else "",
            "survey_photos_after_last_delivered": len(after)}


def meter_kind(ticket: Ticket) -> str:
    """'direct', 'ct' or 'unknown' from IFS METER_TYPE, then the serial's device code."""
    mt = METER_TYPE_MAP.get(ticket.ifs.meter_type.strip().upper())
    if mt:
        return mt
    info = validate_serial(ticket.ifs.meter_no)
    if info.ct_expected is True:
        return "ct"
    if info.ct_expected is False:
        return "direct"
    return "unknown"



_NAME_IDS = re.compile(r"(?:task|survey_result)_(\d+)_(\d+)_", re.I)


def _digit_diff(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) + abs(len(a) - len(b))


def photo_membership(ticket: Ticket, photos: list[dict]) -> dict:
    """With no photo list in the input, the folder is the photo set. Two checks catch a photo from
    another job in the folder:
      1. Watermark: a photo whose readable task number differs from IFS while other photos match.
         A one-digit difference is treated as a probable OCR misread, not a foreign photo.
      2. File-name IDs: task photos and the survey's survey_result_... references share two numbers
         (e.g. 2554731022_370103). A photo with different numbers is recorded (observation only until
         SEC confirms these numbers are fixed for one ticket).
    """
    ifs_task = ticket.ifs.task_id
    foreign, near = [], []
    for p in photos:
        t = (p.get("watermark") or {}).get("task_id", "")
        if not p.get("ok") or not t or t == ifs_task:
            continue
        if len(t) == len(ifs_task) and _digit_diff(t, ifs_task) == 1:
            near.append({"photo": p["file"], "watermark_task": t})
        else:
            foreign.append({"photo": p["file"], "watermark_task": t})
    any_match = any((p.get("watermark") or {}).get("task_id") == ifs_task for p in photos if p.get("ok"))
    refs = [m.groups() for a in ticket.survey.answers.values() if a.kind == "attachment"
            for m in [_NAME_IDS.search(a.raw)] if m]
    names = {p["file"]: _NAME_IDS.search(p["file"]) for p in photos}
    pairs = [m.groups() for m in names.values() if m]
    ref = Counter(refs).most_common(1)[0][0] if refs else (Counter(pairs).most_common(1)[0][0] if pairs else None)
    differs = [f for f, m in names.items() if ref and m and m.groups() != ref]
    return {
        # only meaningful when some photos DO carry this task; if none do, the task check (D2/D2U) applies
        "foreign_by_watermark": foreign if any_match else [],
        "probable_ocr_misreads": near,
        "name_id_reference": "_".join(ref) if ref else "",
        "name_id_reference_source": "survey references" if refs else ("photo names" if pairs else ""),
        "name_id_differs": differs,
        "names_without_ids": [f for f, m in names.items() if not m],
    }


def run_checks(ticket: Ticket, photos: list[dict], cfg: Config = DEFAULT) -> dict:
    wm = watermark_consensus(photos)
    meter = meter_check(ticket, photos, wm)
    return {
        "watermark": wm,
        "task": task_check(ticket, photos),
        "request": request_check(ticket, wm),
        "date": date_check(ticket, photos),
        "location": location_check(ticket, wm, cfg),
        "meter": meter,
        "meter_kind": meter_kind(ticket),
        "subscription": subscription_check(ticket, photos),
        "breaker": breaker_check(ticket, photos, meter),
        "reading": reading_check(ticket, photos),
        "duplicates": duplicate_photos(photos),
        "quality_issues": [{"photo": p["file"], **{k: v for k, v in p["quality"].items() if k in ("blurry", "dark") and v}}
                           for p in photos if p.get("ok") and (p["quality"]["blurry"] or p["quality"]["dark"])],
        "unreadable_files": [p["file"] for p in photos if not p.get("ok")],
        "survey_photos": survey_photo_gap(ticket, wm),
        "membership": photo_membership(ticket, photos),
    }
