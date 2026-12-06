"""Survey question catalogue, answer dictionary and work-claim keywords.

Every survey key is matched to a canonical id after Arabic normalisation, so spelling
variants ("هل يوجد ملصق تحذيري  على العداد؟" with a double space) still match.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from .arabic import has_arabic, norm_answer, norm_key

RED, YELLOW = "red", "yellow"

# canonical id -> (English question name used in the output, known survey keys)
QUESTIONS: dict[str, tuple[str, list[str]]] = {
    "meter_number_match": ("Is Meter Number matching?", ["هل رقم العداد مطابق؟", "Is Meter Number Correct?", "Is Meter Number matching?"]),
    "torque_wrench_picture": ("Picture of torque wrench", ["صورة مفتاح العزم", "Picture of torque wrench"]),
    "cable_picture": ("Picture for the company cable", ["صورة مفتاح العزم", "Picture for the company cable"]),
    "lug_screw": ("Company lug screw (tightening force 35)", ["مسمار مربط الشركة (قوة الشد 35)", "مسمار مربط الشركة", "company lug screw (tightening force 35, 22 or 55)", "Company lug screw (tightening force 35)"]),
    "meter_picture": ("Picture for meter", ["صورة للعداد", "Picture for meter"]),
    "box_picture": ("Picture of full box exterior", ["صورة لكامل الصندوق من الخارج", "picture for meter box", "picture for the whole box from outside", "Picture of full box exterior"]),
    "ct_ratio_match": ("Is CT Ratio matching?", ["هل نسبة محول التيار مطابق؟", "Is CT Ratio Correct?", "Is CT Ratio matching?"]),
    "site_cleaning": ("Is Site Cleaning Done?", ["هل تم تنظيف الموقع؟", "Is Site Cleaning Done?"]),
    "meter_reachable": ("Meter can be reached", ["هل يمكن الوصول للعداد", "Meter can be reached"]),
    "subscription_match": ("Is Subscription Number matching?", ["هل رقم الاشتراك مطابق؟", "Is Subscription Number Correct?", "Is Subscription Number matching?"]),
    "breaker_match": ("Is Circuit Breaker matching?", ["هل رقم القاطع مطابق؟", "Is Circuit Breaker Correct?", "Is Circuit Breaker matching?"]),
    "supply_source": ("Is Source of Supply correct?", ["هل مصدر التغذية صحيح؟", "Is Source of Supply Correct?"]),
    "box_material": ("Box Material / Type", ["نوع الصندوق", "Box Type", "Box Material / Type"]),
    "meter_box_type": ("Meter Box Type", ["نوع صندوق العداد", "Meter Box Type"]),
    "box_status": ("Box Status", ["حالة الصندوق", "Box Status"]),
    "breaker_condition": ("Breaker Condition", ["حالة القاطع", "Breaker Condition"]),
    "meter_condition": ("Meter Condition", ["حالة العداد", "Meter Condition"]),
    "action_taken": ("Action Taken", ["الاجراء المتخذ", "الإجراء المتخذ", "Action Taken"]),
    "remarks": ("Remarks exist", ["توجد ملاحظات", "ملاحظات", "Remarks"]),
    "ct_condition": ("Current Transformer (CT)", ["محول التيار", "Transformer Condition"]),
    "sticker_placed_meter": ("Did you place warning sticker on meter?", ["هل تم وضع ملصق تحذيري على العداد؟", "Did you put anti-tampering warning stickers on the meter?"]),
    "sticker_placed_box": ("Did you put warning sticker on meter box?", ["هل تم وضع ملصق تحذيري على الصندوق؟", "Did you put anti-tampering warning stickers on the meter box?"]),
    "sticker_exists_box": ("Is there warning sticker on meter box?", ["هل يوجد ملصق تحذيري على صندوق العداد؟", "is there anti-tampering warning stickers on the meter box?"]),
    "sticker_exists_meter": ("Is there warning sticker on meter?", ["هل يوجد ملصق تحذيري على العداد؟", "is there anti-tampering warning stickers on the meter?"]),
}

# Survey fields that are data, not questions.
EXTRA_FIELDS: dict[str, list[str]] = {
    "meter_reading": ["قراءة العداد"],
    "meter_voltage": ["جهد العداد"],
    "meter_number_entered": ["رقم العداد"],
    "meter_model": ["نوع العداد"],
    "new_meter_number": ["رقم العداد - جديد", "رقم العداد الجديد"],
    "new_meter_reading": ["قراءة العداد - جديد", "قراءة العداد الجديد"],
    "new_meter_digits": ["عدد الخانات - جديد"],
    "breaker_capacity_entered": ["سعة القاطع"],
    "work_type": ["نوع العمل"],
}

# Master lists, in output order.
MM_QUESTIONS = [
    ("meter_number_match", RED), ("torque_wrench_picture", YELLOW), ("lug_screw", YELLOW),
    ("meter_picture", RED), ("box_picture", RED), ("ct_ratio_match", RED), ("site_cleaning", YELLOW),
    ("meter_reachable", RED), ("subscription_match", RED), ("breaker_match", RED), ("supply_source", YELLOW),
    ("box_material", RED), ("meter_box_type", RED), ("box_status", RED), ("breaker_condition", RED),
    ("meter_condition", RED), ("action_taken", RED), ("remarks", RED), ("ct_condition", RED),
    ("sticker_placed_meter", YELLOW), ("sticker_exists_box", YELLOW), ("sticker_exists_meter", YELLOW),
]
IE_QUESTIONS = [
    ("meter_number_match", RED), ("meter_picture", RED), ("cable_picture", RED), ("box_picture", RED),
    ("lug_screw", YELLOW), ("ct_ratio_match", RED), ("site_cleaning", YELLOW), ("meter_reachable", RED),
    ("subscription_match", RED), ("breaker_match", RED), ("supply_source", YELLOW), ("box_material", RED),
    ("meter_box_type", RED), ("box_status", RED), ("breaker_condition", RED), ("meter_condition", RED),
    ("action_taken", RED), ("remarks", RED), ("sticker_placed_box", YELLOW), ("sticker_placed_meter", YELLOW),
    ("sticker_exists_box", YELLOW), ("sticker_exists_meter", YELLOW),
]


def question_list(category: str) -> list[tuple[str, str]]:
    return IE_QUESTIONS if category == "IMPROVE AND EXTRACT" else MM_QUESTIONS


# Answer dictionary: normalised answer -> English value. Keys are passed through norm_answer.
_ANSWERS_RAW = {
    "مطابق": "Correct", "غير مطابق": "Incorrect", "correct": "Correct", "incorrect": "Incorrect",
    "not correct": "Incorrect", "matching": "Correct", "not matching": "Incorrect",
    "نعم": "Yes", "لا": "No", "yes": "Yes", "no": "No",
    "تم": "Done", "done": "Done", "35": "35", "22": "22", "55": "55",
    "جيد": "Good", "good": "Good", "سيء": "Bad", "سيئ": "Bad", "bad": "Bad",
    "تالف": "Damaged", "damaged": "Damaged", "مكسور": "Broken", "broken": "Broken",
    "أخرى": "Other", "اخرى": "Other", "other": "Other", "others": "Other",
    "غير موجود": "Not present", "not present": "Not present", "not exist": "Not present",
    "لا ينطبق": "Not applicable", "not applicable": "Not applicable", "n/a": "Not applicable",
    "مفرد": "Single", "single": "Single", "singular": "Single",
    "مزدوج": "Double", "ثنائي": "Double", "double": "Double", "dual": "Double",
    "رباعي": "Quad", "quad": "Quad", "quadrant": "Quad",
    "فايبر": "Fiber", "فيبر": "Fiber", "فايبر جلاس": "Fiber", "fiber": "Fiber", "fibre": "Fiber",
    "حديد": "Steel", "معدن": "Steel", "ستيل": "Steel", "صاج": "Steel", "steel": "Steel", "iron": "Steel", "metal": "Steel",
    "عن بعد": "Remote", "remote": "Remote",
    "مفصول عن بعد": "Remotely disconnected", "remotely disconnected": "Remotely disconnected",
    "direct": "Direct", "مباشر": "Direct",
    "answer skipped": "", "skipped": "",
}
ANSWERS = {norm_answer(k).lower(): v for k, v in _ANSWERS_RAW.items()}

ATTACHMENT_RE = re.compile(r"survey_result_(\d+)_(\d+)_(\d{14})\.(?:jpe?g|png)", re.I)
ATTACHMENT_REF_RE = re.compile(r"(?:المرفق|attachment)\s*#?\s*\d+", re.I)

# Work claims recognised in Action Taken / Remarks (normalised Arabic or English keywords).
WORK_CLAIMS: dict[str, list[str]] = {
    "meter_replaced": ["استبدال العداد", "تغيير العداد", "meter replaced", "replace meter", "replaced the meter"],
    "box_replaced": ["استبدال الصندوق", "تغيير الصندوق", "box replaced", "replace box"],
    "breaker_replaced": ["استبدال القاطع", "تغيير القاطع", "breaker replaced", "replace breaker"],
    "terminals_tightened": ["شد الاطراف", "ربط الاطراف", "شد المرابط", "tighten", "tightened"],
    "sticker_installed": ["ملصق", "sticker"],
    "cleaning_done": ["تنظيف", "clean"],
    "glass_or_door": ["زجاج", "باب", "glass", "door"],
    "no_maintenance_needed": ["لا يحتاج الي صيانه", "لا يحتاج صيانه", "no maintenance needed", "does not need maintenance"],
    "maintenance_not_done": ["لم يتم", "maintenance not done", "not done"],
}

GENERIC_TEXT = {norm_answer(x).lower() for x in [
    "ok", "sound", "task completed", "completed", "done", "meter ok", "needs change", "سليم", "العداد سليم", "تم",
]}


@dataclass
class Answer:
    raw: str
    value: str = ""            # English canonical value ("Yes", "Correct", ...) or "" when free text/empty
    detail: str = ""           # text after "Yes - ..."
    kind: str = "empty"        # enum | attachment | number | free_text | empty
    attachment_time: str = ""  # YYYYMMDDHHMMSS from a survey_result file name
    needs_translation: bool = False

    @property
    def answered(self) -> bool:
        return self.kind != "empty"

    def english(self) -> str:
        if self.kind == "attachment":
            return self.raw.strip()
        if self.value:
            return self.value + (f" - {self.detail}" if self.detail else "")
        return self.raw.strip()


def parse_answer(raw) -> Answer:
    text = "" if raw is None else str(raw)
    norm = norm_answer(text)
    low = norm.lower()
    if not low or low in ("answer skipped", "skipped", "null", "none"):
        return Answer(raw=text, kind="empty")
    m = ATTACHMENT_RE.search(text)
    if m:
        return Answer(raw=text, kind="attachment", attachment_time=m.group(3))
    if ATTACHMENT_REF_RE.search(text):
        return Answer(raw=text, kind="attachment")
    if low in ANSWERS:
        return Answer(raw=text, value=ANSWERS[low], kind="enum")
    # "نعم - يمكن الوصول للعداد" -> Yes + detail
    parts = re.split(r"\s+[-–]\s+", norm, maxsplit=1)
    if len(parts) == 2 and parts[0].lower() in ANSWERS:
        return Answer(raw=text, value=ANSWERS[parts[0].lower()], detail=parts[1], kind="enum",
                      needs_translation=has_arabic(parts[1]))
    if re.fullmatch(r"[\d\s.,/]+", low):
        return Answer(raw=text, value=low.strip(), kind="number")
    return Answer(raw=text, kind="free_text", needs_translation=has_arabic(text))


def claims_in(text: str) -> list[str]:
    """Work items named in free text (Action Taken / Remarks)."""
    t = norm_answer(text).lower()
    found = []
    for claim, words in WORK_CLAIMS.items():
        if any(norm_answer(w).lower() in t for w in words):
            found.append(claim)
    return found


def is_generic(text: str) -> bool:
    return norm_answer(text).lower() in GENERIC_TEXT


@dataclass
class Survey:
    answers: dict[str, Answer] = field(default_factory=dict)      # canonical id -> answer
    extras: dict[str, str] = field(default_factory=dict)          # extra field id -> raw value
    unmapped: dict[str, str] = field(default_factory=dict)        # survey key -> raw value
    source_keys: dict[str, str] = field(default_factory=dict)     # canonical id -> original survey key


def _index(category: str) -> tuple[dict[str, str], dict[str, str]]:
    """normalised key -> canonical id, for questions (category aware) and extras."""
    q_index: dict[str, str] = {}
    ids = [qid for qid, _ in question_list(category)]
    # ids of the other list too, so extra questions (e.g. sticker_placed_box on an MM ticket) are kept
    ids += [qid for qid in QUESTIONS if qid not in ids]
    for qid in ids:
        # The Arabic torque-wrench key means "company cable picture" on Improve & Extract tickets.
        if category == "IMPROVE AND EXTRACT" and qid == "torque_wrench_picture":
            continue
        if category != "IMPROVE AND EXTRACT" and qid == "cable_picture":
            continue
        for k in QUESTIONS[qid][1]:
            q_index.setdefault(norm_key(k), qid)
    x_index = {norm_key(k): xid for xid, keys in EXTRA_FIELDS.items() for k in keys}
    return q_index, x_index


def map_survey(raw: dict, category: str) -> Survey:
    q_index, x_index = _index(category)
    s = Survey()
    for key, value in (raw or {}).items():
        nk = norm_key(key)
        if nk in x_index:
            s.extras[x_index[nk]] = "" if value is None else str(value)
            continue
        qid = q_index.get(nk)
        if qid is None:
            # prefix match (e.g. lug screw key with a different force in brackets)
            for cand_key, cand_id in q_index.items():
                if len(cand_key) > 8 and nk.startswith(cand_key + " "):
                    qid = cand_id
                    break
        if qid is None:
            best = difflib.get_close_matches(nk, list(q_index), n=1, cutoff=0.92)
            qid = q_index[best[0]] if best else None
        if qid is None or qid in s.answers:
            s.unmapped[key] = "" if value is None else str(value)
            continue
        s.answers[qid] = parse_answer(value)
        s.source_keys[qid] = key
    return s


# ------------------------------------------------------------------ survey definitions per task type

import json as _json
from pathlib import Path as _Path

_DEF_PATH = _Path(__file__).with_name("survey_definitions.json")


def load_definitions(path: str | None = None) -> dict:
    return _json.loads(_Path(path or _DEF_PATH).read_text(encoding="utf-8"))


def definition_for(task_type: str, category: str, defs: dict | None = None) -> dict:
    """The survey definition for a ticket, found ONLY through the explicit TASK_TYPE mapping.

    An unmapped or empty TASK_TYPE gets the 'unknown_task_type' definition: every master-list question
    is required and it is not approved. It never inherits the approval of its category.
    """
    defs = defs or load_definitions()
    tt = (task_type or "").strip().upper()
    mapped = defs.get("task_types", {}).get(tt) if tt else None
    if mapped and mapped in defs["definitions"]:
        d = dict(defs["definitions"][mapped])
        d["key"], d["mapped_from"] = mapped, tt
        return d
    d = dict(defs["unknown_task_type"])
    d["key"] = tt or "NO TASK TYPE"
    d["mapped_from"] = ""
    d["approved"] = False
    d["source"] = f"TASK_TYPE '{tt}' has no mapping in survey_definitions.json" if tt else "TASK_TYPE is empty"
    d["question_list"] = "IE" if category == "IMPROVE AND EXTRACT" else "MM"
    d["required"] = [q for q, _ in question_list(category)]
    d.setdefault("required_extras", [])
    return d
