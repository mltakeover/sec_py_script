"""The single model call (Qwen3-VL-235B-A22B-Instruct): every distinct photo, one structured answer.

Principle: the model LOOKS and REPORTS; code COMPARES and DECIDES. The prompt and the answer schema are
plain files in secqc/prompts/ (judgment_v2.md, judgment_v2.schema.json) so they can be reviewed and changed
without touching code; their hash is recorded with every result.

The review follows SEC's proposed AI-Based Quality Assurance framework (Meter_Maintenance_Phase_2_1_1):
documentation completeness (components), answer consistency (questions) and visible technical condition
(observations), each finding linked to a photo, a place in it (bbox_2d, 0-1000 relative, Qwen3-VL's grounding
format), a confidence and its visibility limits.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import re
from pathlib import Path

from .catalogue import parse_answer
from .checks import meter_rule, photo_time_key
from .config import ModelConfig
from .identity import compare_subscription, validate_serial
from .questions import QResult

PROMPT_DIR = Path(__file__).parent / "prompts"
PROMPT_ID = "judgment_v2"


def load_prompt(prompt_id: str = PROMPT_ID, prompt_dir: Path = PROMPT_DIR) -> tuple[str, dict, str]:
    """Return (system prompt, answer schema, version). The version is a hash of both files."""
    text = (prompt_dir / f"{prompt_id}.md").read_text(encoding="utf-8")
    raw_schema = (prompt_dir / f"{prompt_id}.schema.json").read_text(encoding="utf-8")
    version = hashlib.sha256((text + "\n" + raw_schema).encode("utf-8")).hexdigest()[:12]
    return text.strip(), json.loads(raw_schema), version


SYSTEM_PROMPT, SCHEMA, PROMPT_VERSION = load_prompt()

COMPONENTS = SCHEMA["properties"]["components"]["items"]["properties"]["component"]["enum"]
OBSERVATION_TYPES = SCHEMA["properties"]["observations"]["items"]["properties"]["type"]["enum"]
VIEWS = SCHEMA["properties"]["evidence_views"]["items"]["properties"]["view"]["enum"]
# Burning, exposed conductors and insulation damage: the framework's approval gate (section 7).
CRITICAL_TYPES = {"burn_mark", "charring", "melting", "arcing_mark", "exposed_conductor", "exposed_strands",
                  "cracked_insulation", "cut_insulation"}
CONDITION_QUESTIONS = {"box_status": "meter_box", "meter_condition": "meter", "breaker_condition": "circuit_breaker",
                       "ct_condition": "current_transformers"}

# Which views each check needs. Used only to record which checks lost a view when photos had to be omitted.
VIEWS_FOR = {
    "meter_number_match": ["meter"], "meter_picture": ["meter"], "meter_condition": ["meter"],
    "box_picture": ["context"], "box_material": ["context"], "box_status": ["context"],
    "meter_box_type": ["context", "meter"], "subscription_match": ["context", "meter"],
    "breaker_match": ["breaker"], "breaker_condition": ["breaker"], "ct_ratio_match": ["ct", "context"],
    "ct_condition": ["ct", "context"], "site_cleaning": ["first", "last", "context"],
    "meter_reachable": ["meter", "context"], "cable_picture": ["breaker", "context"],
    "action_taken": ["first", "last", "meter"], "remarks": ["first", "last"],
    "sticker_placed_meter": ["first", "last", "meter"], "sticker_placed_box": ["first", "last", "context"],
    "sticker_exists_meter": ["first", "meter"], "sticker_exists_box": ["first", "context"],
}
_VIEW_ROTATION = ["meter", "breaker", "ct", "context"]


# --------------------------------------------------------------------------- photos: all distinct, within budget

def _view_of(p: dict) -> str:
    return {"meter": "meter", "breaker": "breaker", "ct": "ct"}.get(p.get("photo_type"), "context")


def _near_duplicate(a: dict, b: dict, bits: int) -> bool:
    if a.get("sha256") and a.get("sha256") == b.get("sha256"):
        return True
    try:
        return bin(int(a["dhash"], 16) ^ int(b["dhash"], 16)).count("1") <= bits
    except (KeyError, ValueError, TypeError):
        return False


def _dims(p: dict) -> tuple[int, int]:
    size = p.get("model_copy_size")
    if size:
        return int(size[0]), int(size[1])
    try:
        from PIL import Image
        with Image.open(p["model_copy"]) as im:
            return im.size
    except Exception:   # noqa: BLE001 - unknown size: assume a 4:3 photo
        return 1280, 960


def _scaled(w: int, h: int, long_side: int) -> tuple[int, int]:
    s = min(1.0, long_side / max(w, h))
    return max(1, round(w * s)), max(1, round(h * s))


def image_tokens(w: int, h: int, patch: int = 32) -> int:
    """Qwen3-VL: one visual token per 32x32 pixels (16-pixel patches merged 2x2), plus start/end tokens."""
    return math.ceil(w / patch) * math.ceil(h / patch) + 2


def _time_order(photos: list[dict]) -> list[dict]:
    keyed = [(photo_time_key(p) or "", i, p) for i, p in enumerate(photos)]
    if all(k for k, _, _ in keyed):
        keyed.sort(key=lambda x: (x[0], x[1]))
    return [p for _, _, p in keyed]


def plan_photos(ev: dict, mcfg: ModelConfig) -> dict:
    """Send every distinct photo, as large as the image-token budget allows.

    1. Exact and near duplicates (same SHA-256, or dHash within mcfg.duplicate_bits) are sent once.
    2. The long side is the largest size between mcfg.min_long_side and mcfg.max_long_side at which all
       distinct photos fit mcfg.image_token_budget.
    3. Only if they do not fit even at the minimum size (or exceed mcfg.max_photos) are the lowest-priority
       photos left out, and every one left out is recorded. Priority: photos named by a verification or the
       replacement check, the first and last photo, the sharpest photo of each view, then the rest spread
       across views.
    """
    photos = _time_order([p for p in ev["photos"] if p.get("ok")])
    distinct, duplicates = [], []
    for p in photos:
        twin = next((d for d in distinct if _near_duplicate(p, d, mcfg.duplicate_bits)), None)
        if twin is None:
            distinct.append(p)
        else:
            duplicates.append({"file": p["file"], "duplicate_of": twin["file"]})

    named: list[str] = []
    for v in ev.get("verifications", []):
        if v.get("status") == "pending":
            named += v.get("photos", [])[:1]
    rep = ev.get("checks", {}).get("meter", {}).get("replacement", {})
    if rep.get("status") == "pending_position_check":
        named += rep.get("position_check_photos", [])
    dup_of = {d["file"]: d["duplicate_of"] for d in duplicates}
    named = [dup_of.get(f, f) for f in named]

    sharp = lambda p: (p.get("quality", {}).get("blurry", False), -p.get("quality", {}).get("blur", 0))  # noqa: E731
    order: list[dict] = []

    def add(p):
        if p is not None and p not in order:
            order.append(p)
    for f in named:
        add(next((p for p in distinct if p["file"] == f), None))
    if distinct:
        add(distinct[0])
        add(distinct[-1])
    for v in _VIEW_ROTATION:
        cands = sorted([p for p in distinct if _view_of(p) == v], key=sharp)
        add(cands[0] if cands else None)
    pools = {v: sorted([p for p in distinct if _view_of(p) == v and p not in order], key=sharp)
             for v in _VIEW_ROTATION}
    while any(pools.values()):
        for v in _VIEW_ROTATION:
            if pools[v]:
                add(pools[v].pop(0))

    dims = {p["file"]: _dims(p) for p in order}

    def total(sel, side):
        return sum(image_tokens(*_scaled(*dims[p["file"]], side)) for p in sel)

    chosen = order[:max(1, mcfg.max_photos)] if order else []
    while chosen and total(chosen, mcfg.min_long_side) > mcfg.image_token_budget and len(chosen) > 1:
        chosen = chosen[:-1]
    side = mcfg.max_long_side
    while side > mcfg.min_long_side and total(chosen, side) > mcfg.image_token_budget:
        side -= 32
    side = max(side, mcfg.min_long_side)
    omitted = [p["file"] for p in order if p not in chosen]
    pos = {p["file"]: i for i, p in enumerate(photos)}
    chosen.sort(key=lambda p: pos[p["file"]])

    # Checks that lost every photo of a view they need (only possible when photos were omitted).
    def exists(v):
        return bool(distinct) if v in ("first", "last") else any(_view_of(p) == v for p in distinct)

    def sent(v):
        if v == "first":
            return bool(distinct) and distinct[0] in chosen
        if v == "last":
            return bool(distinct) and distinct[-1] in chosen
        return any(_view_of(p) == v for p in chosen)
    coverage = {}
    for q in [q["qid"] for q in ev.get("for_model", [])]:
        need = VIEWS_FOR.get(q, ["context"])
        coverage[q] = {"needs": need, "missing_views": [v for v in need if exists(v) and not sent(v)]}
    return {"send": chosen, "long_side": side, "image_tokens": total(chosen, side) if chosen else 0,
            "omitted": omitted, "duplicates": duplicates, "coverage": coverage, "photos_ok": len(photos)}


def encode_photo(p: dict, long_side: int, quality: int = 85) -> dict:
    """The model copy, resized to long_side, as an OpenAI-style image part."""
    from PIL import Image
    with Image.open(p["model_copy"]) as im:
        im = im.convert("RGB")
        if max(im.size) > long_side:
            im.thumbnail((long_side, long_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality)
    data = base64.b64encode(buf.getvalue()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}}


# --------------------------------------------------------------------------- the message

def required_components(ev: dict, fcfg=None) -> list[str]:
    from .config import FrameworkConfig
    fcfg = fcfg or FrameworkConfig()
    req = list(ev.get("survey_definition", {}).get("required_components") or fcfg.required_components)
    if ev.get("checks", {}).get("meter_kind") == "ct" and "current_transformers" not in req:
        req.append("current_transformers")
    return req


def _record_lines(ev: dict, pid: dict | None = None) -> list[str]:
    """The contractor's answers as recorded (English, with the original when it differs). An answer that is
    a photo attachment says whether that photo is among the photos sent (and its ID) or not."""
    from .catalogue import QUESTIONS
    pid = pid or {}
    out = []
    for qid, a in ev.get("survey", {}).get("answers", {}).items():
        eng, raw = a.get("english", ""), a.get("raw", "")
        name = QUESTIONS.get(qid, (qid,))[0]
        if a.get("kind") == "attachment":
            f = raw.strip()
            where = f"photo {pid[f]}" if f in pid else "not among the photos sent"
            out.append(f"- {name}: attached photo {f} ({where})")
            continue
        line = f"- {name}: {eng or raw or 'not answered'}"
        if raw and raw != eng:
            line += f" (original: {raw})"
        out.append(line)
    for k, v in (ev.get("survey", {}).get("extras") or {}).items():
        if v:
            out.append(f"- {k.replace('_', ' ')}: {v}")
    return out or ["- none"]


def build_messages(ev: dict, mcfg: ModelConfig | None = None) -> list[dict]:
    mcfg = mcfg or ModelConfig()
    ifs = ev["ifs"]
    c = ev["checks"]
    plan = plan_photos(ev, mcfg)
    sel = plan["send"]
    asked = [q for q in ev["for_model"] if not plan["coverage"].get(q["qid"], {}).get("missing_views")]
    skipped = [q["qid"] for q in ev["for_model"] if plan["coverage"].get(q["qid"], {}).get("missing_views")]
    verifs = [v for v in ev.get("verifications", []) if v.get("status") == "pending"]
    ev["model_request"] = {
        "prompt": {"id": PROMPT_ID, "version": PROMPT_VERSION},
        "photos": [p["file"] for p in sel],
        # The model names photos by these short IDs (fewer output tokens, no copying of long file names).
        "photo_ids": {f"P{i}": p["file"] for i, p in enumerate(sel, 1)},
        "omitted": plan["omitted"], "duplicates": plan["duplicates"],
        "long_side": plan["long_side"], "image_tokens_est": plan["image_tokens"],
        "coverage": plan["coverage"], "asked": [q["qid"] for q in asked], "insufficient_evidence": skipped,
        "verifications": [v["vid"] for v in verifs],
        "required_components": required_components(ev),
    }
    task_type = ifs.get("task_type") or ifs.get("category") or "unknown"
    facts = [
        f"Task {ifs['task_id']}, task type {task_type}. Survey form: {ev.get('survey_definition', {}).get('key', '')}.",
        f"Required components for this review: {', '.join(ev['model_request']['required_components'])}.",
        f"IFS meter {ifs['meter_no']} (meter kind {c['meter_kind']}), IFS breaker {ifs['breaker_capacity']}A, "
        f"IFS subscription {ifs['subs_nbr']}.",
        f"Code found: meter check {c['meter']['status']} ({c['meter']['reason']}); "
        f"breaker {c['breaker'].get('reason', '')}; subscription {c['subscription'].get('reason', '')}.",
    ]
    rep = c["meter"]["replacement"]
    if rep.get("claimed"):
        facts.append(f"The contractor reports a meter replacement: new meter {rep.get('new_meter_reference') or '?'}.")
    pid = {f: i for i, f in ev["model_request"]["photo_ids"].items()}
    tasks = [f"[qid:{q['qid']}] {q['question']}: {q['task']}" for q in asked]
    repl = []
    if rep.get("status") == "pending_position_check":
        old_p, new_p = rep["position_check_photos"]
        repl = [f"Old meter {ifs['meter_no']} is in photo {pid.get(old_p, old_p)}; new meter "
                f"{rep['new_meter_reference']} is in photo {pid.get(new_p, new_p)}. Is the new meter installed in "
                f"the old meter's position?"]
    vtasks = [f"[vid:{v['vid']}] Photo {pid.get(v['photos'][0], v['photos'][0])}: {v['task']}"
              for v in verifs if v.get("photos")]
    to_translate = {k: v["raw"] for k, v in ev["survey"]["answers"].items() if v.get("needs_translation")}
    n_all = len(ev["photos"])
    head = (f"PHOTOS ({len(sel)} sent of {n_all}; {len(plan['duplicates'])} duplicates sent once"
            + (f"; {len(plan['omitted'])} left out to fit the image budget" if plan["omitted"] else "")
            + "; time order). Use these photo IDs as 'image':")
    content: list[dict] = [{"type": "text", "text": "\n".join([
        "TASK", *facts, "",
        "CONTRACTOR'S RECORD (as recorded; compare with the photos, never change it)", *_record_lines(ev, pid), "",
        "QUESTIONS (answer each, using its qid)", *(tasks or ["none"]), "",
        "VERIFY (answer each, using its vid)", *(vtasks or ["none"]), "",
        "REPLACEMENT CHECK", *(repl or ["none"]), "",
        "TEXTS TO TRANSLATE (qid: text)", *([f"{k}: {v}" for k, v in to_translate.items()] or ["none"]), "",
        head])}]
    for i, p in enumerate(sel, 1):
        w = p.get("watermark", {})
        when = " ".join(x for x in (w.get("date_iso", ""), w.get("time", "")) if x) or photo_time_key(p) or "time unknown"
        content.append({"type": "text", "text": f"Photo P{i} ({when}; code type: {p.get('photo_type')})"})
        content.append(encode_photo(p, plan["long_side"], mcfg.jpeg_quality))
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}]


# --------------------------------------------------------------------------- validation

_RESULT = {"consistent": "pass", "inconsistent": "fail", "insufficient_evidence": "cannot_check",
           "not_applicable": "na", "pass": "pass", "fail": "fail", "cannot_check": "cannot_check"}
_KIND = {"contradicted": "contradicted", "safety": "safety", "other": "other"}
_MAX_TEXT = 300


def to_file_names(ans: dict, ids: dict) -> dict:
    """Replace the model's photo IDs (P1, P2, ...) by file names, everywhere an image is named.
    A file name given instead of an ID is kept as it is; anything else is checked by validate()."""
    if not ids:
        return ans
    m = lambda v: ids.get(v.strip(), v) if isinstance(v, str) else v   # noqa: E731
    out = dict(ans)
    for key in ("questions", "meter_labels", "plates", "breaker_amps", "verifications", "observations", "connections"):
        out[key] = [{**x, "image": m(x.get("image", ""))} if isinstance(x, dict) else x for x in (ans.get(key) or [])]
    for key in ("components", "evidence_views"):
        out[key] = [{**x, "images": [m(f) for f in (x.get("images") or [])]} if isinstance(x, dict) else x
                    for x in (ans.get(key) or [])] if ans.get(key) is not None else None
        if out[key] is None:
            out.pop(key)
    if isinstance(ans.get("tightening"), dict):
        out["tightening"] = {**ans["tightening"], "image": m(ans["tightening"].get("image", ""))}
    if isinstance(ans.get("replacement_position"), dict):
        rp = ans["replacement_position"]
        out["replacement_position"] = {**rp, "old_image": m(rp.get("old_image", "")),
                                       "new_image": m(rp.get("new_image", ""))}
    return out


def valid_bbox(b) -> bool:
    return (isinstance(b, list) and len(b) == 4 and all(isinstance(x, (int, float)) for x in b)
            and all(0 <= x <= 1000 for x in b) and b[0] < b[2] and b[1] < b[3])


def _short(s) -> str:
    s = s if isinstance(s, str) else ("" if s is None else str(s))
    return s if len(s) <= _MAX_TEXT else s[:_MAX_TEXT - 1] + "…"


def validate(ev: dict, ans: dict) -> dict:
    """Check every reference the model made against what it was given.

    Errors (the ticket goes to human review): an item cites a photo that was not supplied.
    Warnings (recorded, not blocking): a bounding box out of range, an item with no photo, a component the
    review did not report, over-long lists or text.
    """
    mr = ev.get("model_request", {})
    sent = set(mr.get("photos", []))
    errors: list[str] = []
    warnings: list[str] = []
    ans = to_file_names(ans, mr.get("photo_ids") or {})
    out = dict(ans)

    def ok(item, what):
        img = (item or {}).get("image", "")
        if img and img not in sent:
            errors.append(f"{what} cites photo '{img}', which was not supplied")
            return False
        return True

    def fix_bbox(item, what):
        b = item.get("bbox_2d")
        if b in (None, []):
            item["bbox_2d"] = []
        elif not valid_bbox(b):
            warnings.append(f"{what}: bounding box {b} is not valid 0-1000 coordinates; dropped")
            item["bbox_2d"] = []
        else:
            item["bbox_2d"] = [int(round(x)) for x in b]

    qs = []
    for a in ans.get("questions", []) or []:
        a = dict(a)
        fix_bbox(a, f"question {a.get('qid')}")
        if ok(a, f"question {a.get('qid')}"):
            qs.append(a)
        else:
            qs.append({**a, "result": "insufficient_evidence", "image": "", "bbox_2d": [],
                       "evidence": "The photo review cited a photo that was not supplied, so its answer was not used."})
    out["questions"] = qs
    for key, what in (("meter_labels", "meter label"), ("plates", "plate"), ("breaker_amps", "breaker reading"),
                      ("verifications", "verification")):
        out[key] = [x for x in (ans.get(key) or []) if ok(x, what)]

    obs = []
    for i, o in enumerate((ans.get("observations") or [])):
        o = {k: (_short(v) if isinstance(v, str) else v) for k, v in dict(o).items()}
        what = f"observation {i + 1} ({o.get('type', '?')})"
        if not ok(o, what):
            continue
        fix_bbox(o, what)
        if o.get("type") not in OBSERVATION_TYPES:
            o["type"] = "other"
        if not o.get("image"):
            warnings.append(f"{what} names no photo; treated as low confidence")
            o["confidence"] = "low"
        obs.append(o)
    if len(obs) > 20:
        warnings.append(f"{len(obs)} observations reported; the first 20 are kept")
        obs = obs[:20]
    out["observations"] = obs

    conns = []
    for i, cn in enumerate(ans.get("connections") or []):
        cn = {k: (_short(v) if isinstance(v, str) else v) for k, v in dict(cn).items()}
        what = f"connection {cn.get('ref') or i + 1}"
        if not ok(cn, what):
            continue
        fix_bbox(cn, what)
        conns.append(cn)
    if len(conns) > 32:
        warnings.append(f"{len(conns)} connections reported; the first 32 are kept")
        conns = conns[:32]
    out["connections"] = conns

    comps, seen = [], set()
    for cp in ans.get("components") or []:
        cp = dict(cp)
        name = cp.get("component")
        if name not in COMPONENTS or name in seen:
            continue
        seen.add(name)
        imgs = []
        for f in cp.get("images") or []:
            if f in sent:
                imgs.append(f)
            elif f:
                errors.append(f"component {name} cites photo '{f}', which was not supplied")
        cp["images"] = imgs
        cp["limits"], cp["na_reason"] = _short(cp.get("limits", "")), _short(cp.get("na_reason", ""))
        comps.append(cp)
    for name in COMPONENTS:
        if name not in seen and ans.get("components") is not None:
            warnings.append(f"component {name} was not reported by the photo review")
            comps.append({"component": name, "coverage": "not_reported", "side_basis": "not_relevant", "images": [],
                          "limits": "Not reported by the photo review.", "na_reason": ""})
    out["components"] = comps

    views = []
    for v in ans.get("evidence_views") or []:
        v = dict(v)
        v["images"] = [f for f in (v.get("images") or []) if f in sent]
        views.append(v)
    out["evidence_views"] = views

    tg = dict(ans.get("tightening") or {})
    if tg.get("image") and tg["image"] not in sent:
        errors.append(f"tightening cites photo '{tg['image']}', which was not supplied")
        tg["image"] = ""
    out["tightening"] = tg

    rp = dict(ans.get("replacement_position") or {})
    for k in ("old_image", "new_image"):
        if rp.get(k) and rp[k] not in sent:
            errors.append(f"replacement check cites photo '{rp[k]}', which was not supplied")
            rp[k] = ""
    out["replacement_position"] = rp
    out["_validation_errors"] = errors
    out["_validation_warnings"] = warnings
    return out


# --------------------------------------------------------------------------- merge

def unresolved(o: dict) -> bool:
    return o.get("after_status") != "corrected"


def derived_findings(ans: dict) -> None:
    """The legacy decision table reads 'safety_findings' and 'unreported_observations'; derive them from
    the framework observations so the legacy decision stays comparable in shadow mode."""
    obs = ans.get("observations") or []
    ans["safety_findings"] = [
        {"finding": f"{o['type'].replace('_', ' ')}: {o.get('description', '')}".strip(": "), "image": o.get("image", "")}
        for o in obs if o.get("type") in CRITICAL_TYPES and o.get("confidence") == "high" and unresolved(o)]
    if any(o.get("type") == "wrong_phase_order" and o.get("confidence") == "high" for o in obs):
        ans["phase_order_wrong"] = True
    ans["unreported_observations"] = [
        {"observation": o.get("description") or o["type"].replace("_", " "), "image": o.get("image", "")}
        for o in obs if o.get("reported_by_contractor") == "no"]


def merge(ev: dict, qresults: list[QResult], ans: dict, ticket) -> tuple[list[QResult], dict]:
    """Validate the model's answer, then fold it into the question results. Code does every comparison.

    Returns (qresults, validated_answer). A reading from the model alone can never reject: it needs a
    second source (OCR/barcode reading of the same value, or two photos). The contractor's original answer
    is never changed: a translation goes to QResult.answer, the original stays in QResult.original_answer.
    """
    ans = validate(ev, ans)
    derived_findings(ans)
    by_q = {a.get("qid"): a for a in ans.get("questions", [])}
    c = ev["checks"]
    tr = {t.get("qid"): t.get("english", "") for t in (ans.get("translations") or []) if isinstance(t, dict)}
    insufficient = set(ev.get("model_request", {}).get("insufficient_evidence", []))
    _merge_verifications(ev, ans)
    _merge_replacement(ev, ans)
    for r in qresults:
        if not r.original_answer:
            r.original_answer = r.answer
        if r.qid in tr and tr[r.qid] and any("؀" <= ch <= "ۿ" for ch in r.answer):
            r.answer = tr[r.qid]
        if r.result != "pending":
            continue
        r.source = "model"
        if r.qid in insufficient:
            views = ev["model_request"]["coverage"][r.qid]["missing_views"]
            r.result, r.fail_class = "fail", "cannot_check"
            r.evidence = f"Insufficient evidence: no {' or '.join(views)} photo could be included in the review."
            continue
        a = by_q.get(r.qid, {})
        if r.qid == "meter_number_match":
            _merge_meter(r, ev, ans)
            continue
        if r.qid == "subscription_match":
            _merge_plate(r, ev, ticket, ans)
            continue
        if r.qid == "breaker_match":
            _merge_breaker(r, ticket, ans, c)
            continue
        if r.qid == "meter_box_type":
            _merge_box_type(r, ticket, ans)
            continue
        res = _RESULT.get(a.get("result"), "cannot_check")
        img = a.get("image") or ""
        r.evidence = a.get("evidence") or "The photo review gave no answer for this question."
        r.image_filename = img
        r.bbox_2d = list(a.get("bbox_2d") or [])
        if res in ("pass", "fail") and not img:
            res = "cannot_check"
            r.evidence = "The photo review did not name the photo its answer rests on."
        if r.qid == "meter_reachable":
            said = ticket.survey.answers["meter_reachable"].value if "meter_reachable" in ticket.survey.answers else ""
            if said == "No":
                # "Cannot be reached": photos agreeing -> D7; photos showing the meter worked on -> D7B.
                r.result, r.fail_class = "fail", {"pass": "reject_unreachable",
                                                  "fail": "contradicted_unreachable"}.get(res, "cannot_check")
            else:
                # "Can be reached" (or anything else): an ordinary check. Confirmed -> pass; blocked -> D10.
                r.result, r.fail_class = {"pass": ("pass", ""), "fail": ("fail", "contradicted")}.get(
                    res, ("fail", "cannot_check"))
            continue
        if r.qid == "action_taken" and c["meter"]["replacement"].get("claimed") \
                and not c["meter"]["replacement"].get("shown"):
            # A generic "work done" answer can never confirm a replacement; only its own check can.
            rep = c["meter"]["replacement"]
            r.result, r.fail_class, r.image_filename = "fail", "cannot_check", ""
            r.evidence = f"The contractor reports a meter replacement, but {rep.get('reason', 'it is not shown')}."
            continue
        if res == "pass":
            r.result, r.fail_class = "pass", ""
        elif res == "fail":
            r.result, r.fail_class = "fail", _KIND.get(a.get("fail_kind"), "other")
        elif res == "na":
            r.result, r.fail_class = "fail", "not_applicable"
        else:
            r.result, r.fail_class = "fail", "cannot_check"
            if not a:
                r.evidence = "The photo review gave no answer for this question."
    _condition_vs_observations(qresults, ans)
    return qresults, ans


def _condition_vs_observations(qresults: list[QResult], ans: dict) -> None:
    """Framework comparison rules: a 'Good' condition answer and a clearly visible, unresolved defect on
    the same component are inconsistent (a burn, exposed conductor or insulation damage: suspected hazard)."""
    obs = [o for o in ans.get("observations", []) if o.get("confidence") == "high" and unresolved(o)
           and o.get("type") not in ("waste_left", "other")]
    for r in qresults:
        comp = CONDITION_QUESTIONS.get(r.qid)
        if not comp or r.result != "pass" or not r.answer.startswith("Good"):
            continue
        hit = [o for o in obs if o.get("component") == comp]
        if not hit:
            continue
        o = sorted(hit, key=lambda x: x.get("type") not in CRITICAL_TYPES)[0]
        critical = o["type"] in CRITICAL_TYPES
        r.result, r.fail_class = "fail", "safety" if critical else "contradicted"
        r.image_filename, r.bbox_2d = o.get("image", ""), list(o.get("bbox_2d") or [])
        r.evidence = (f"The contractor answered Good, but the photo shows {o['type'].replace('_', ' ')}"
                      f"{': ' + o['description'] if o.get('description') else ''}.")


def _merge_verifications(ev: dict, ans: dict) -> None:
    got = {v["vid"]: v for v in ans.get("verifications", [])}
    for v in ev.get("verifications", []):
        if v.get("status") != "pending":
            continue
        a = got.get(v["vid"])
        v["status"] = "done"
        v["model_value"] = (a or {}).get("value", "")
        val = re.sub(r"\D", "", v["model_value"])
        if v["vid"] == "task_id":
            t = ev["checks"]["task"]
            if a and a.get("image") in t.get("photos", []) and val == t.get("watermark_task"):
                t.update({"verified": True, "verified_by": "ocr+model"})
                v["outcome"] = "confirmed"
            elif val and val == ev["ifs"]["task_id"]:
                t.update({"status": "PASS", "verified": True, "verified_by": "model re-read",
                          "reason": "the model read the IFS task number; the OCR reading was wrong"})
                v["outcome"] = "ocr_corrected"
            else:
                v["outcome"] = "not_confirmed"
        elif v["vid"] == "meter_reading":
            rd = ev["checks"]["reading"]
            if a and a.get("image") in rd.get("photos", []) and val and int(val) == rd.get("display"):
                rd.update({"verified": True, "verified_by": "ocr+model"})
                v["outcome"] = "confirmed"
            elif val and str(rd.get("entered")) == val:
                rd.update({"status": "PASS", "verified": True, "verified_by": "model re-read",
                           "reason": "the model read the entered reading on the display; the OCR reading was wrong"})
                v["outcome"] = "ocr_corrected"
            else:
                v["outcome"] = "not_confirmed"


def _merge_replacement(ev: dict, ans: dict) -> None:
    """Confirm a replacement only from the structured replacement_position answer, and only when it names
    exactly the two photos code chose (old meter, new meter) and says 'yes' with a reason."""
    rep = ev["checks"]["meter"]["replacement"]
    if rep.get("status") != "pending_position_check":
        return
    old_p, new_p = rep["position_check_photos"]
    rp = ans.get("replacement_position") or {}
    rep["model_answer"] = rp
    if rp.get("old_image") != old_p or rp.get("new_image") != new_p:
        rep.update({"status": "position_not_confirmed", "shown": False,
                    "reason": f"the photo review did not compare the expected photos ({old_p} and {new_p})"})
    elif rp.get("same_position") == "yes" and rp.get("evidence", "").strip():
        rep.update({"status": "confirmed", "shown": True,
                    "reason": f"the new meter sits in the old meter's position ({rp['evidence'].strip()})"})
    else:
        rep.update({"status": "position_not_confirmed", "shown": False,
                    "reason": "the photos do not show the new meter in the old meter's position"})


def _code_serials(ev) -> set[str]:
    out = set()
    for p in ev["photos"]:
        for sres in p.get("candidates", {}).get("serials", []):
            out.add(sres["serial"])
        for b in p.get("barcodes", []):
            if b.get("text"):
                out.add(b["text"].strip().upper())
    return out


def _merge_meter(r, ev, ans):
    I = ev["ifs"]["meter_no"]  # noqa: E741
    W = ev["checks"]["meter"]["watermark_meter"]
    labels = [m for m in ans.get("meter_labels", []) if m.get("readable") and m.get("image")]
    serials = [m["serial"].strip().upper() for m in labels]
    P = I if I in serials else (serials[0] if serials else None)
    other_unread = bool(ans.get("other_meter_unread")) if P != I else False
    rule, status = meter_rule(P, W, I, other_unread)
    photos_with_P = {m["image"] for m in labels if m["serial"].strip().upper() == (P or "")}
    from .checks import distinct_sources, source_groups
    corroborated = bool(P) and (P in _code_serials(ev) or
                                distinct_sources(photos_with_P, source_groups(ev["photos"])) >= 2)
    ev["checks"]["meter"].update({"status": status, "rule_id": rule, "physical_meter": P, "read_by": "model",
                                  "model_serials": serials, "other_meter_unread": other_unread,
                                  "verified_reject": status == "REJECTED" and corroborated})
    r.image_filename = next(iter(sorted(photos_with_P)), "")
    if status == "APPROVED":
        r.result, r.fail_class, r.evidence = "pass", "", f"The meter label reads {P}, which matches IFS."
    elif status == "REJECTED":
        r.result = "fail"
        r.fail_class = "reject_meter" if corroborated else "unverified_reject_meter"
        r.evidence = f"The meter number does not match: the photo shows {P}, but IFS has {I}." + (
            "" if corroborated else " Only one reading supports this, so it needs confirming.")
    else:
        r.result, r.fail_class = "fail", "meter_unconfirmed"
        r.evidence = (f"The meter in the photo ({P}) is not the IFS meter ({I}), and another meter's number cannot be read."
                      if P else "No photo shows the meter label so that it can be read.")


def _merge_plate(r, ev, ticket, ans):
    plates = [p for p in ans.get("plates", []) if p.get("image")]
    own = [p for p in plates if p.get("ifs_meter_compartment")]
    if not plates:
        r.result, r.fail_class = "fail", "refer_plate"
        r.evidence = "No subscription number plate is visible in any photo."
        return
    ocr_plates = {p["plate"] for p in ev["checks"]["subscription"].get("plates", [])}
    for p in (own or plates):
        sr = compare_subscription(p["plate"], ticket.ifs.subs_nbr, plate_certain=False)
        if sr.result == "match":
            r.result, r.fail_class, r.image_filename = "pass", "", p.get("image", "")
            r.evidence = f"The plate reads {p['plate']}, which matches IFS {ticket.ifs.subs_nbr}."
            return
    if not own:
        r.result, r.fail_class, r.image_filename = "fail", "refer_plate", plates[0].get("image", "")
        r.evidence = "Plates were read, but none could be tied to the IFS meter's compartment, and none matches IFS."
        return
    p = own[0]
    printed_certain = p.get("kind") == "printed" and bool(p.get("certain"))
    sr = compare_subscription(p["plate"], ticket.ifs.subs_nbr, plate_certain=printed_certain)
    corroborated = p["plate"] in ocr_plates
    r.image_filename = p.get("image", "")
    if sr.reject_allowed and len(own) == 1:
        r.result = "fail"
        r.fail_class = "reject_plate" if corroborated else "unverified_reject_plate"
        r.evidence = f"The plate reads {p['plate']}, but IFS has {ticket.ifs.subs_nbr}." + (
            "" if corroborated else " Only one reading supports this, so it needs confirming.")
    else:
        r.result, r.fail_class = "fail", "refer_plate"
        why = "the IFS number has an unusual length" if sr.unusual_length else "the plate is not fully certain"
        r.evidence = f"The plate reads {p['plate']}, which does not clearly match IFS {ticket.ifs.subs_nbr}; {why}."


def _merge_breaker(r, ticket, ans, c):
    """D6 needs all three: the model ties the breaker to the IFS meter, the IFS meter itself is confirmed,
    and OCR read the same amperage in the same photo (two independent readers)."""
    linked = [b for b in ans.get("breaker_amps", []) if b.get("ifs_meter_breaker") and b.get("image")]
    if not linked:
        r.result, r.fail_class = "fail", "cannot_check"
        r.evidence = "No breaker reading could be tied to the IFS meter, so the rating cannot be checked."
        return
    a, img = linked[0]["amps"], linked[0]["image"]
    r.image_filename = img
    ifs_a = ticket.ifs.breaker_capacity
    max_a = validate_serial(ticket.ifs.meter_no).max_breaker_a
    ocr_same = any(x["amps"] == a and x["photo"] == img for x in c["breaker"].get("readings", []))
    meter_identified = c["meter"].get("status") == "APPROVED"
    if ifs_a is not None and a != ifs_a:
        ok = ocr_same and meter_identified
        r.result = "fail"
        r.fail_class = "reject_breaker" if ok else "unverified_reject_breaker"
        if ok:
            why = ""
        elif not meter_identified:
            why = " The IFS meter itself is not confirmed, so the breaker cannot be tied to it."
        else:
            why = " Only one reading supports this, so it needs confirming."
        r.evidence = f"The breaker shows {a}A, but IFS has {ifs_a}A." + why
    elif max_a and a > max_a:
        r.result, r.fail_class, r.evidence = "fail", "other", f"The breaker shows {a}A, above the meter's maximum of {max_a}A."
    else:
        r.result, r.fail_class, r.evidence = "pass", "", f"The breaker shows {a}A, which matches IFS."


def _merge_box_type(r, ticket, ans):
    want = {"Single": 1, "Double": 2, "Quad": 4}.get(parse_answer(ticket.survey.answers["meter_box_type"].raw).value)
    n = ans.get("meter_displays") or 0
    if not n:
        r.result, r.fail_class, r.evidence = "fail", "cannot_check", "The meter box cannot be seen well enough to count the meters."
    elif want is None or want == n:
        r.result, r.fail_class, r.evidence = "pass", "", f"The box holds {n} meter{'s' if n > 1 else ''}, as the contractor said."
    else:
        r.result, r.fail_class = "fail", "contradicted"
        r.evidence = f"The contractor answered {r.answer}, but the photos show {n} meter displays."


# --------------------------------------------------------------------------- call

def needs_model(ev: dict) -> bool:
    """The framework review (components, connections, observations) needs the model for every ticket
    that has at least one readable photo, not only when a question is left open."""
    return any(p.get("ok") for p in ev.get("photos", []))


async def judge(ev: dict, backend, mcfg: ModelConfig | None = None) -> dict:
    if not needs_model(ev):
        return {}
    msgs = build_messages(ev, mcfg or ModelConfig())
    return await backend.complete(msgs, SCHEMA)


def judge_sync(ev: dict, backend, mcfg: ModelConfig | None = None) -> dict:
    return asyncio.run(judge(ev, backend, mcfg))
