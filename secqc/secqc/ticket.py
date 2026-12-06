"""Load one ticket (input JSON + photos) and normalise the IFS record."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from .catalogue import Survey, map_survey

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_TS14 = re.compile(r"(20\d{12})")


def _first(d: dict, *keys, default=""):
    lower = {k.lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(k.lower())
        if v not in (None, ""):
            return v
    return default


def _to_int(v) -> int | None:
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def _to_float(v) -> float | None:
    try:
        f = float(str(v).strip())
        return f if f != 0 else None
    except (TypeError, ValueError):
        return None


def _day(v) -> str:
    """Any date/time string -> YYYY-MM-DD ('' if it cannot be read)."""
    s = str(v or "").strip()
    if not s:
        return ""
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    for fmt in ("%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s.split()[0], fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


@dataclass
class IFS:
    task_id: str = ""
    request_id: str = ""
    task_type: str = ""
    req_type: str = ""
    activity: str = ""
    category_raw: str = ""
    category: str = ""            # METER MAINTENANCE | IMPROVE AND EXTRACT
    sticker_task: bool = False
    meter_no: str = ""
    new_meter_no: str = ""        # agreed new-meter reference, when IFS carries one
    subs_nbr: str = ""
    breaker_capacity: int | None = None
    meter_type: str = ""
    meter_condition: str = ""
    meter_voltage: str = ""
    work_day: str = ""
    work_day_source: str = ""
    lat: float | None = None
    lng: float | None = None
    premise_id: str = ""
    office_cd: str = ""
    raw: dict = field(default_factory=dict)

    def to_dict(self):
        d = asdict(self)
        d.pop("raw")
        return d


def normalise_ifs(rec: dict) -> IFS:
    i = IFS(raw=rec)
    i.task_id = re.sub(r"\D", "", str(_first(rec, "TASK_ID", "case_id", "task_id")))
    i.request_id = re.sub(r"\D", "", str(_first(rec, "REQUEST_ID", "request_id")))
    i.task_type = str(_first(rec, "TASK_TYPE", "task_type")).strip()
    i.req_type = str(_first(rec, "REQ_TYPE", "req_type")).strip()
    i.activity = str(_first(rec, "activity")).strip()
    i.category_raw = str(_first(rec, "category")).strip()
    blob = " ".join([i.task_type, i.req_type, i.activity, i.category_raw]).upper()
    if "IMPROVE" in blob or "EXTRACT" in blob or "تحسين" in blob:
        i.category = "IMPROVE AND EXTRACT"
    else:
        i.category = "METER MAINTENANCE"
    i.sticker_task = bool(re.search(r"STICKER|ملصق", blob, re.I))
    i.meter_no = str(_first(rec, "METER_NO", "meter_no")).strip().upper()
    i.new_meter_no = str(_first(rec, "NEW_METER_NO", "new_meter_no", "NEW_METER")).strip().upper()
    i.subs_nbr = str(_first(rec, "SUBS_NBR", "subs_nbr")).strip()
    i.breaker_capacity = _to_int(_first(rec, "BREAKER_CAPACITY", "breaker_capacity"))
    i.meter_type = str(_first(rec, "METER_TYPE", "meter_type")).strip()
    i.meter_condition = str(_first(rec, "METER_CONDITION", "meter_condition")).strip()
    i.meter_voltage = str(_first(rec, "METER_VOLTAGE", "meter_voltage")).strip()
    for key in ("COMPLETE_TIME", "date_time", "CLOSED_TIME"):
        d = _day(_first(rec, key))
        if d:
            i.work_day, i.work_day_source = d, key
            break
    i.lat = _to_float(_first(rec, "LAT", "lat", "latitude"))
    i.lng = _to_float(_first(rec, "LNG", "lng", "lon", "longitude"))
    i.premise_id = str(_first(rec, "PREMISE_ID", "premise_id"))
    i.office_cd = str(_first(rec, "office_cd", "OFFICE_CD"))
    return i


@dataclass
class Photo:
    path: Path
    name: str
    file_time: str = ""        # YYYYMMDDHHMMSS from the file name, when present
    seq: int | None = None     # order from the manifest, when given
    sha256: str = ""           # expected hash from the manifest, when given
    size_bytes: int | None = None


@dataclass
class Manifest:
    source: str                # "ifs" (photo list in the input JSON) or "folder_scan" (no list given)
    list_key: str = ""         # where the list was found, e.g. "ifs_record.images"
    declared_total: int | None = None                       # e.g. total_images in the IFS record
    rows: int = 0                                           # rows in the list, valid or not
    listed: list[str] = field(default_factory=list)         # valid, unique file names from the list
    invalid_rows: list[dict] = field(default_factory=list)  # rows with no usable image file name
    duplicate_rows: list[str] = field(default_factory=list) # the same file listed more than once
    missing: list[str] = field(default_factory=list)        # listed but not on disk
    extra: list[str] = field(default_factory=list)          # on disk but not listed: NOT processed
    hash_mismatch: list[str] = field(default_factory=list)
    size_mismatch: list[str] = field(default_factory=list)
    count_problems: list[str] = field(default_factory=list) # declared vs listed vs available

    @property
    def complete(self) -> bool:
        return not (self.missing or self.invalid_rows or self.duplicate_rows or self.hash_mismatch
                    or self.size_mismatch or self.count_problems)

    def to_dict(self):
        d = asdict(self)
        d["complete"] = self.complete
        return d


@dataclass
class Ticket:
    folder: Path
    ifs: IFS
    survey_raw: dict
    survey: Survey
    photos: list[Photo]
    manifest: Manifest


def _input_json(folder: Path) -> Path:
    if not folder.is_dir():
        raise FileNotFoundError(f"ticket folder not found: {folder.resolve()} (check the path; relative paths "
                                f"start from {Path.cwd()})")
    for name in ("input.json", "ticket.json", "input_original.json"):
        if (folder / name).exists():
            return folder / name
    found = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".json"
                   and not p.name.startswith(("evidence", "result", ".")))
    if not found:
        here = sorted(p.name + ("/" if p.is_dir() else "") for p in folder.iterdir() if not p.name.startswith("."))
        sub = [n for n in here if n.endswith("/")]
        raise FileNotFoundError(
            f"no input JSON (*.json) directly in {folder.resolve()}. It contains: {', '.join(here[:12]) or 'nothing'}"
            + (f". If the JSON and photos are inside {sub[0]}, point at that folder instead." if sub else ""))
    return found[0]


_LIST_KEYS = ("images", "image_list", "image_details", "task_images", "photos", "photo_list", "attachments", "files")
_NAME_KEYS = ("image_name", "imagename", "image_file", "image_path", "file_name", "filename", "photo_name",
              "name", "path", "image", "file")
_COUNT_KEYS = ("total_images", "image_count", "images_count", "no_of_images", "total_photos", "photo_count")
_IMG_EXT = re.compile(r"\.(jpe?g|png|webp|bmp)$", re.I)


def _ci(d: dict, keys) -> tuple[str, object] | tuple[None, None]:
    low = {str(k).lower(): k for k in d}
    for k in keys:
        if k in low:
            return low[k], d[low[k]]
    return None, None


def _row_name(item) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        _, v = _ci(item, _NAME_KEYS)
        return str(v).strip() if v not in (None, "") else ""
    return ""


def _looks_like_photo_list(v) -> bool:
    if not isinstance(v, list) or not v:
        return False
    return all(isinstance(x, (str, dict)) for x in v) and any(_IMG_EXT.search(_row_name(x) or "") for x in v)


def _find_manifest(data: dict, rec: dict) -> tuple[str, list] | tuple[None, None]:
    """The photo list: a known key in the IFS record or top level, else any list of image-file rows."""
    for holder_name, holder in (("ifs_record", rec), ("top_level", data)):
        if not isinstance(holder, dict):
            continue
        k, v = _ci(holder, _LIST_KEYS)
        if isinstance(v, list):
            return f"{holder_name}.{k}", v
        for k2, v2 in holder.items():
            if _looks_like_photo_list(v2):
                return f"{holder_name}.{k2}", v2
    return None, None


def _declared_total(data: dict, rec: dict) -> int | None:
    for holder in (rec, data):
        if isinstance(holder, dict):
            _, v = _ci(holder, _COUNT_KEYS)
            if v not in (None, ""):
                return _to_int(v)
    return None


def _parse_rows(rows: list) -> tuple[list[dict], list[dict], list[str]]:
    """Validate every row. Returns (valid entries, invalid rows, duplicate names). Nothing is dropped silently."""
    valid, invalid, dups, seen = [], [], [], set()
    for i, item in enumerate(rows):
        raw = _row_name(item)
        if not raw:
            keys = sorted(item) if isinstance(item, dict) else type(item).__name__
            invalid.append({"row": i, "reason": f"no image file name (fields: {keys})"})
            continue
        name = Path(raw.replace("\\", "/")).name
        if not _IMG_EXT.search(name):
            invalid.append({"row": i, "reason": f"'{raw}' is not an image file name"})
            continue
        if name in seen:
            dups.append(name)
            continue
        seen.add(name)
        e = {"name": name, "seq": i, "sha256": "", "size": None}
        if isinstance(item, dict):
            _, sq = _ci(item, ("seq", "seq_no", "order", "image_seq"))
            if sq not in (None, ""):
                e["seq"] = _to_int(sq)
            _, h = _ci(item, ("sha256", "hash", "checksum"))
            e["sha256"] = str(h or "").lower()
            _, sz = _ci(item, ("sizebytes", "size_bytes", "size", "file_size"))
            e["size"] = _to_int(sz) if sz not in (None, "") else None
        valid.append(e)
    return valid, invalid, dups


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_ticket(folder: str | Path) -> Ticket:
    folder = Path(folder)
    data = json.loads(_input_json(folder).read_text(encoding="utf-8"))
    rec = data.get("ifs_record") or data.get("ifs") or data.get("IFS")
    survey_raw = (data.get("question_&_answer_inspection_data") or data.get("survey")
                  or data.get("inspection_data"))
    # Fall back on position: the first block is the IFS record, the second the questions and answers.
    blocks = [v for v in data.values() if isinstance(v, dict)]
    if rec is None and blocks:
        rec = blocks[0]
    if survey_raw is None and len(blocks) > 1:
        survey_raw = blocks[1]
    rec, survey_raw = rec or {}, survey_raw or {}
    ifs = normalise_ifs(rec)

    on_disk = {p.name: p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in PHOTO_EXT}
    list_key, rows = _find_manifest(data, rec)
    declared = _declared_total(data, rec)
    photos: list[Photo] = []
    if rows is not None:
        # The list in the input decides which photos belong to the ticket. Every row is validated.
        valid, invalid, dups = _parse_rows(rows)
        man = Manifest(source="ifs", list_key=list_key, declared_total=declared, rows=len(rows),
                       listed=[e["name"] for e in valid], invalid_rows=invalid, duplicate_rows=dups)
        for e in valid:
            p = on_disk.get(e["name"])
            if p is None:
                man.missing.append(e["name"])
                continue
            m = _TS14.search(p.stem)
            ph = Photo(path=p, name=p.name, file_time=m.group(1) if m else "", seq=e.get("seq"),
                       sha256=e.get("sha256", ""), size_bytes=e.get("size"))
            if ph.size_bytes and p.stat().st_size != ph.size_bytes:
                man.size_mismatch.append(p.name)
            if ph.sha256 and _sha256(p) != ph.sha256:
                man.hash_mismatch.append(p.name)
            photos.append(ph)
        man.extra = sorted(n for n in on_disk if n not in set(man.listed))
        photos.sort(key=lambda ph: (ph.seq if ph.seq is not None else 10**9, ph.file_time, ph.name))
        if declared is not None and declared != len(rows):
            man.count_problems.append(f"IFS declares {declared} images but the list has {len(rows)} rows")
        if declared is not None and declared != len(photos):
            man.count_problems.append(f"IFS declares {declared} images but {len(photos)} listed photos are available")
    else:
        man = Manifest(source="folder_scan", declared_total=declared, rows=0, listed=sorted(on_disk))
        for name in sorted(on_disk):
            p = on_disk[name]
            m = _TS14.search(p.stem)
            photos.append(Photo(path=p, name=name, file_time=m.group(1) if m else ""))
        if photos and all(ph.file_time for ph in photos):
            photos.sort(key=lambda ph: ph.file_time)
        if declared is not None and declared != len(photos):
            man.count_problems.append(f"IFS declares {declared} images but the folder has {len(photos)}")
    return Ticket(folder=folder, ifs=ifs, survey_raw=survey_raw, survey=map_survey(survey_raw, ifs.category),
                  photos=photos, manifest=man)
