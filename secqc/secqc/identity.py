"""Meter serial validation and subscription-number comparison (prompt sections 6 and 10.7)."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from .arabic import digits_to_latin
from .config import DEVICE_CODES

SERIAL_RE = re.compile(r"^[A-Z]{3}\d{13}$")


@dataclass
class SerialInfo:
    serial: str
    valid: bool
    problems: list[str] = field(default_factory=list)
    year: int | None = None
    device_code: str | None = None
    device_type: str | None = None
    ct_expected: bool | None = None
    max_breaker_a: int | None = None

    def to_dict(self):
        return asdict(self)


def validate_serial(serial: str) -> SerialInfo:
    s = (serial or "").strip().upper()
    info = SerialInfo(serial=s, valid=False)
    if len(s) != 16:
        info.problems.append(f"length is {len(s)}, expected 16")
    if not re.fullmatch(r"[A-Z]{3}", s[:3]):
        info.problems.append("characters 1-3 are not all letters")
    if not re.fullmatch(r"\d{13}", s[3:16]) or len(s) < 16:
        info.problems.append("characters 4-16 are not all digits")
    if len(s) >= 8 and s[3:8].isdigit():
        info.year = 2000 + int(s[3:5])
        if info.year < 2020:
            info.problems.append(f"year {info.year} is before 2020")
        info.device_code = s[5:8]
        dev = DEVICE_CODES.get(info.device_code)
        if dev is None:
            info.problems.append(f"device code {info.device_code} is not 205/206/207/208/210")
        else:
            info.device_type = dev["type"]
            info.ct_expected = dev["ct"]
            info.max_breaker_a = dev["max_breaker_a"]
    info.valid = not info.problems
    return info


def same_serial(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.strip().upper() == b.strip().upper()


# ---------------------------------------------------------------- subscription number

def _digits(text: str) -> str:
    return re.sub(r"\D", "", digits_to_latin(text or ""))


def plate_groups(plate: str) -> list[str]:
    """'012/34/567' -> ['012', '34', '567'] (Arabic digits converted, any of / \\ - as separator)."""
    t = digits_to_latin(plate or "")
    return [g for g in re.split(r"\s*[/\\\-]\s*", t.strip()) if g.isdigit()]


def ifs_groupings(subs_nbr: str) -> list[dict]:
    """Every grouping the rules allow for an IFS subscription number, most likely first.

    <=10 digits: last 8 -> 3/2/3.  14 digits: last 10 -> 2/2/6.
    Any other length has no rule in the prompt: both groupings are tried and the
    result can never be reject-level (unusual_length=True).
    """
    raw = digits_to_latin(subs_nbr or "").strip()
    if re.search(r"[/\\\-]", raw):
        g = plate_groups(raw)
        return [{"name": "as_stored", "groups": g, "unusual_length": False}] if g else []
    d = _digits(raw)
    if not d:
        return []
    out = []
    n = len(d)
    if n <= 10:
        x = d[-8:].rjust(8, "0")
        out.append({"name": "last8_3-2-3", "groups": [x[:3], x[3:5], x[5:]], "unusual_length": False})
    elif n == 14:
        x = d[-10:]
        out.append({"name": "last10_2-2-6", "groups": [x[:2], x[2:4], x[4:]], "unusual_length": False})
    else:
        x8 = d[-8:]
        x10 = d[-10:].rjust(10, "0")
        out.append({"name": "last8_3-2-3", "groups": [x8[:3], x8[3:5], x8[5:]], "unusual_length": True})
        out.append({"name": "last10_2-2-6", "groups": [x10[:2], x10[2:4], x10[4:]], "unusual_length": True})
    return out


def _eq_num(a: str, b: str) -> bool:
    return a.isdigit() and b.isdigit() and int(a) == int(b)


def _match_groups(plate: list[str], ifs: list[str], as_stored: bool) -> bool:
    if len(plate) == 2:  # 2 groups = A and C
        plate = [plate[0], "00", plate[1]] if len(ifs) == 3 else plate
    if as_stored:
        # compare from the right; the first plate group matches when the IFS group ends with it
        if len(plate) > len(ifs):
            return False
        p, i = plate[::-1], ifs[::-1]
        for k, pg in enumerate(p):
            ig = i[k]
            last = k == len(p) - 1
            if last:
                if not (_eq_num(pg, ig) or ig.lstrip("0").endswith(pg.lstrip("0") or "0")):
                    return False
            elif not _eq_num(pg, ig):
                return False
        return True
    if len(plate) != len(ifs):
        return False
    return all(_eq_num(p, i) for p, i in zip(plate, ifs))


@dataclass
class SubscriptionResult:
    result: str                 # match | mismatch | cannot_check
    reason: str
    plate: str = ""
    plate_groups: list[str] = field(default_factory=list)
    ifs_groups: list[str] = field(default_factory=list)
    grouping: str = ""
    reversed_order: bool = False
    unusual_length: bool = False
    reject_allowed: bool = False

    def to_dict(self):
        return asdict(self)


def compare_subscription(plate: str, subs_nbr: str, plate_certain: bool) -> SubscriptionResult:
    """Compare one plate reading with IFS SUBS_NBR.

    plate_certain: True only for a printed or engraved plate read fully and clearly.
    A mismatch is reject-level only when plate_certain and the IFS length has a rule.
    """
    pg = plate_groups(plate)
    if len(pg) < 2:
        return SubscriptionResult("cannot_check", "the plate does not have two or three groups of digits", plate=plate)
    joined = "".join(pg)
    if len(set(joined)) == 1 or (len(joined) >= 5 and joined in "01234567890123456789"):
        return SubscriptionResult("cannot_check", "a repeated digit or counting sequence is not a plate", plate=plate)
    groupings = ifs_groupings(subs_nbr)
    if not groupings:
        return SubscriptionResult("cannot_check", "IFS has no subscription number", plate=plate, plate_groups=pg)
    unusual = any(g["unusual_length"] for g in groupings)
    for g in groupings:
        as_stored = g["name"] == "as_stored"
        if _match_groups(pg, g["groups"], as_stored):
            return SubscriptionResult("match", "the plate matches IFS", plate, pg, g["groups"], g["name"],
                                      False, unusual, False)
        if _match_groups(pg[::-1], g["groups"], as_stored):
            return SubscriptionResult("match", "the plate matches IFS when read in reverse group order", plate, pg,
                                      g["groups"], g["name"], True, unusual, False)
    first = groupings[0]
    return SubscriptionResult(
        "mismatch",
        "the plate does not match IFS" + (" (IFS number has an unusual length)" if unusual else ""),
        plate, pg, first["groups"], first["name"], False, unusual,
        reject_allowed=plate_certain and not unusual,
    )
