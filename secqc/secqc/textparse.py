"""Regex parsing of OCR lines: watermark fields and equipment text candidates.

OCR on the samples glues tokens ("Date:03/05/202607:09") and sometimes misreads
punctuation ("Location529.63..."), so every pattern tolerates missing spaces and
stray characters. Every value found here is a candidate until the checks confirm it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .arabic import digits_to_latin
from .identity import validate_serial

# --------------------------------------------------------------------------- helpers

_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1",
                            "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2", "G": "6"})
_LETTER_FIX = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G"})


def compact(text: str) -> str:
    return re.sub(r"\s+", "", digits_to_latin(text or ""))


def fix_serial(letters: str, digits: str) -> str:
    return letters.upper().translate(_LETTER_FIX) + digits.translate(_DIGIT_FIX)


SERIAL_LOOSE = re.compile(r"([A-Za-z0-9]{3})([0-9OoDQIl|SsBZzG]{13})(?![0-9])")


def find_serials(text: str) -> list[str]:
    """Valid 16-character meter serials in a line, after OCR confusion fixes."""
    out = []
    t = compact(text)
    for m in SERIAL_LOOSE.finditer(t):
        cand = fix_serial(m.group(1), m.group(2))
        if validate_serial(cand).valid and cand not in out:
            out.append(cand)
    return out


# --------------------------------------------------------------------------- watermark

@dataclass
class Watermark:
    task_id: str = ""
    request_id: str = ""
    meter_no: str = ""
    date_raw: str = ""
    date_iso: str = ""          # YYYY-MM-DD (watermark is MM/DD/YYYY)
    time: str = ""
    lat: float | None = None
    lng: float | None = None
    lines: list[str] = field(default_factory=list)

    @property
    def readable(self) -> bool:
        return bool(self.task_id or self.meter_no or self.date_iso)


_TASK = re.compile(r"Task\s*[I1l]d\s*[:\-]?\s*(\d{6,10})", re.I)
_REQ = re.compile(r"Re[qg]uest\s*[I1l]d\s*[:\-]?\s*(\d{6,10})", re.I)
_METER = re.compile(r"Meter\s*N[o0]\s*[:\-.]?\s*([A-Za-z0-9]{16})", re.I)
_DATE = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(20\d{2})\s*(\d{1,2})\s*:\s*(\d{2})")
_DATE_ONLY = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(20\d{2})")
_LATLNG = re.compile(r"([1-3]\d\.\d{4,})\s*[,،]\s*([3-5]\d\.\d{4,})")


def parse_watermark(lines: list[str]) -> Watermark:
    wm = Watermark(lines=list(lines))
    text = " | ".join(digits_to_latin(x) for x in lines)
    if m := _TASK.search(text):
        wm.task_id = m.group(1)
    if m := _REQ.search(text):
        wm.request_id = m.group(1)
    if m := _METER.search(text.replace(" ", "")) or _METER.search(text):
        raw = m.group(1)
        serials = find_serials(raw)
        wm.meter_no = serials[0] if serials else raw.upper()
    dm = _DATE.search(text) or _DATE_ONLY.search(text)
    if dm:
        mm, dd, yyyy = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            wm.date_raw = dm.group(0)
            wm.date_iso = f"{yyyy:04d}-{mm:02d}-{dd:02d}"
            if dm.re is _DATE:
                wm.time = f"{int(dm.group(4)):02d}:{dm.group(5)}"
    if m := _LATLNG.search(text.replace(" ", "")):
        wm.lat, wm.lng = float(m.group(1)), float(m.group(2))
    return wm


def is_watermark_line(text: str) -> bool:
    t = text.replace(" ", "").lower()
    return any(k in t for k in ("taskid", "requestid", "meterno", "location", "date:")) or bool(_LATLNG.search(t))


# --------------------------------------------------------------------------- equipment text

_SEC_CONTRACT = re.compile(r"44\d{8}")
_METER_RATING = re.compile(r"(\d{1,3})\s*\(\s*(\d{2,3})\s*\)\s*A", re.I)
_RATED_IN = re.compile(r"\bI\s*n\s*[=\-:]?\s*(\d{2,4})\s*A\b", re.I)
_BARE_AMP = re.compile(r"^\s*(\d{2,4})\s*A\s*$", re.I)
_CURVE = re.compile(r"^\s*[BCD]\s?(\d{2,3})\s*$")
_CT_RATIO = re.compile(r"(?<![\d/])(\d{2,4})\s*/\s*5(?:\s*A)?(?![\d/])", re.I)
_PLATE = re.compile(r"(?<![\d/])(\d{1,6})\s*[/\\]\s*(\d{1,6})(?:\s*[/\\]\s*(\d{1,6}))?(?![\d/])")
_SERIAL_CONTEXT = re.compile(r"meter\s*id|serial|s\s*/\s*n|sr\s*no", re.I)
_BREAKER_WORDS = re.compile(r"breaker|mccb|mcb|moulded|molded|circuit|قاطع", re.I)
_METER_WORDS = re.compile(r"kwh|impulse|iec\s*62052|meter\s*id|kvarh|scroll|md\s*reset|1\.8\.0", re.I)
_CT_WORDS = re.compile(r"\bct\b|ratio|current\s*transformer|محول", re.I)
_KWH = re.compile(r"(\d{4,10}(?:[.,]\d{1,3})?)\s*k\s*w\s*h", re.I)
_PARTIAL_DIGITS = re.compile(r"(?<!\d)(\d{8,13})(?!\d)")


@dataclass
class TextCandidates:
    serials: list[dict] = field(default_factory=list)          # {"serial", "context"}
    partial_serial_digits: list[str] = field(default_factory=list)
    breaker_amps: list[dict] = field(default_factory=list)     # {"amps", "strength", "text"}
    meter_ratings: list[dict] = field(default_factory=list)    # {"base", "max", "text"}
    plates: list[dict] = field(default_factory=list)           # {"plate", "text"}
    ct_ratios: list[dict] = field(default_factory=list)
    display_readings: list[dict] = field(default_factory=list)  # {"kwh", "text"} from the meter LCD
    excluded: list[dict] = field(default_factory=list)         # {"text", "why"}
    breaker_words: bool = False
    meter_words: bool = False
    ct_words: bool = False


def parse_equipment_lines(lines: list[str]) -> TextCandidates:
    c = TextCandidates()
    for raw in lines:
        line = digits_to_latin(raw)
        flat = compact(line)
        if _BREAKER_WORDS.search(line):
            c.breaker_words = True
        if _METER_WORDS.search(line):
            c.meter_words = True
        if _CT_WORDS.search(line):
            c.ct_words = True
        if _SEC_CONTRACT.search(flat) and re.search(r"contract", line, re.I):
            c.excluded.append({"text": raw, "why": "SEC contract number, not a serial or plate"})
            continue
        if re.search(r"item\s*no|temno|itemcode|item\s*code", line, re.I):
            c.excluded.append({"text": raw, "why": "SEC item number"})
            continue
        for s in find_serials(line):
            c.serials.append({"serial": s, "context": "label" if _SERIAL_CONTEXT.search(line) else "text", "text": raw})
        if not find_serials(line):
            for m in _PARTIAL_DIGITS.finditer(flat):
                c.partial_serial_digits.append(m.group(1))
        for m in _KWH.finditer(line):
            c.display_readings.append({"kwh": m.group(1), "text": raw})
        for m in _METER_RATING.finditer(line):
            c.meter_ratings.append({"base": int(m.group(1)), "max": int(m.group(2)), "text": raw})
        line_wo_rating = _METER_RATING.sub(" ", line)
        if re.search(r"\d\s*kA", line_wo_rating, re.I):
            line_wo_rating = re.sub(r"\d+\s*kA", " ", line_wo_rating, flags=re.I)
        for m in _RATED_IN.finditer(line_wo_rating):
            c.breaker_amps.append({"amps": int(m.group(1)), "strength": "rated_in", "text": raw})
        if m := _BARE_AMP.match(line_wo_rating):
            c.breaker_amps.append({"amps": int(m.group(1)), "strength": "bare_label", "text": raw})
        if m := _CURVE.match(line_wo_rating):
            c.breaker_amps.append({"amps": int(m.group(1)), "strength": "curve_label", "text": raw})
        for m in _CT_RATIO.finditer(line):
            if _CT_WORDS.search(line) or len(flat) <= 8:
                c.ct_ratios.append({"ratio": f"{m.group(1)}/5", "text": raw})
        _plates_in(line, raw, c)
    return c


def _plates_in(line: str, raw: str, c: TextCandidates) -> None:
    flat = compact(line)
    for m in _PLATE.finditer(line):
        groups = [g for g in m.groups() if g]
        whole = m.group(0)
        tail = line[m.end():m.end() + 4]
        head = line[max(0, m.start() - 4):m.start()]
        if re.match(r"\s*(v|a|hz|kwh|kvarh|s\d)", tail, re.I) or re.search(r"[a-z]\s*$", head, re.I):
            continue                                     # 230/400V, 50/60Hz, impulse/kWh, TAEM200704/S08
        if len(groups) == 3 and len(groups[2]) == 4 and groups[2].startswith("20"):
            c.excluded.append({"text": raw, "why": "date, not a plate"})
            continue
        if len(groups) == 2 and groups[1] == "5":
            continue                                     # CT ratio
        if len(compact(whole)) < 0.6 * max(len(flat), 1):
            continue                                     # plates stand alone on their line
        c.plates.append({"plate": "/".join(groups), "text": raw})
