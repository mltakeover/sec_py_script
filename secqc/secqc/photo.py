"""Everything done to one photo while it is on disk. No model call.

process_photo() returns a plain dict so it can run in a worker process.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
from PIL import ExifTags, Image, ImageOps

from . import ocr
from .config import DEFAULT, Config
from .textparse import is_watermark_line, parse_equipment_lines, parse_watermark

try:
    import zxingcpp
except ImportError:   # optional
    zxingcpp = None

try:
    from scipy.fft import dct
except ImportError:   # optional
    dct = None


# --------------------------------------------------------------------------- small helpers

def _exif(img: Image.Image) -> dict:
    out: dict = {}
    try:
        ex = img.getexif()
    except Exception:   # noqa: BLE001
        return out
    if not ex:
        return out
    tags = {ExifTags.TAGS.get(k, k): v for k, v in ex.items()}
    for k in ("Make", "Model", "DateTime", "Software"):
        if k in tags:
            out[k.lower()] = str(tags[k]).strip("\x00 ")
    try:
        sub = ex.get_ifd(0x8769)
        if 0x9003 in sub:
            out["datetime_original"] = str(sub[0x9003])
    except Exception:   # noqa: BLE001
        pass
    try:
        gps = ex.get_ifd(0x8825)
        if gps and 2 in gps and 4 in gps:
            def dms(v, ref):
                d = float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
                return -d if ref in ("S", "W") else d
            out["gps"] = [round(dms(gps[2], gps.get(1, "N")), 7), round(dms(gps[4], gps.get(3, "E")), 7)]
    except Exception:   # noqa: BLE001
        pass
    return out


def _gray_small(img: Image.Image, long_side: int = 512) -> np.ndarray:
    g = img.convert("L")
    g.thumbnail((long_side, long_side))
    return np.asarray(g, dtype=np.float32)


def _blur_score(g: np.ndarray) -> float:
    """Variance of the Laplacian: low = blurry."""
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    lap = (g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:] - 4 * g[1:-1, 1:-1])
    return float(lap.var())


def _dhash(img: Image.Image) -> str:
    g = np.asarray(img.convert("L").resize((9, 8), Image.BILINEAR), dtype=np.int16)
    bits = (g[:, 1:] > g[:, :-1]).flatten()
    return f"{int(''.join('1' if b else '0' for b in bits), 2):016x}"


def _phash(img: Image.Image) -> str:
    if dct is None:
        return ""
    g = np.asarray(img.convert("L").resize((32, 32), Image.BILINEAR), dtype=np.float32)
    d = dct(dct(g, axis=0, norm="ortho"), axis=1, norm="ortho")[:8, :8]
    med = np.median(d[1:, 1:]) if d.size else 0
    bits = (d > med).flatten()
    return f"{int(''.join('1' if b else '0' for b in bits), 2):016x}"


def _barcodes(arr: np.ndarray, upscale: bool) -> list[dict]:
    if zxingcpp is None:
        return []
    found = []
    try:
        res = zxingcpp.read_barcodes(arr)
        if not res and upscale and max(arr.shape[:2]) < 2600:
            big = np.asarray(Image.fromarray(arr).resize((arr.shape[1] * 2, arr.shape[0] * 2), Image.LANCZOS))
            res = zxingcpp.read_barcodes(big)
        for b in res:
            found.append({"text": b.text, "format": b.format.name})
    except Exception as e:   # noqa: BLE001
        found.append({"error": str(e)})
    return found


def _crop(img: Image.Image, box, pad: float, out: Path) -> str:
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    px, py = int(w * pad) + 8, int(h * pad * 3) + 8
    c = img.crop((max(0, x0 - px), max(0, y0 - py), min(img.width, x1 + px), min(img.height, y1 + py)))
    out.parent.mkdir(parents=True, exist_ok=True)
    c.save(out, quality=92)
    return str(out)


def _photo_type(cands, barcodes) -> tuple[str, list[str]]:
    """Rule-based photo type from the text found. Replace with a trained classifier later."""
    signs = []
    if cands.serials or barcodes:
        signs.append("meter label")
    if cands.meter_words:
        signs.append("meter text")
    if cands.breaker_words or any(a["strength"] == "rated_in" for a in cands.breaker_amps):
        signs.append("breaker text")
    if cands.ct_words and cands.ct_ratios:
        signs.append("CT label")
    if "meter label" in signs or "meter text" in signs:
        return "meter", signs
    if "breaker text" in signs:
        return "breaker", signs
    if "CT label" in signs:
        return "ct", signs
    return "unknown", signs   # box exterior, cables, site: needs the classifier or the model


# --------------------------------------------------------------------------- main

def process_photo(path: str, out_dir: str, cfg: Config = DEFAULT) -> dict:
    t0 = time.perf_counter()
    p = Path(path)
    timings: dict[str, float] = {}
    rec: dict = {"file": p.name, "ok": False}
    try:
        img = Image.open(p)
        img.load()
    except Exception as e:   # noqa: BLE001
        rec["error"] = f"cannot open: {e}"
        return rec
    rec["exif"] = _exif(img)
    img = ImageOps.exif_transpose(img).convert("RGB")
    W, H = img.size
    rec.update({"ok": True, "width": W, "height": H, "bytes": p.stat().st_size})
    timings["decode"] = time.perf_counter() - t0

    t = time.perf_counter()
    g = _gray_small(img)
    rec["quality"] = {
        "blur": round(_blur_score(g), 1),
        "brightness": round(float(g.mean()), 1),
    }
    rec["quality"]["blurry"] = rec["quality"]["blur"] < cfg.photo.blur_min
    rec["quality"]["dark"] = rec["quality"]["brightness"] < cfg.photo.dark_max
    rec["dhash"], rec["phash"] = _dhash(img), _phash(img)
    timings["quality_hash"] = time.perf_counter() - t

    arr = np.asarray(img)
    t = time.perf_counter()
    lines = ocr.read_lines(arr) if cfg.photo.run_full_ocr else []
    timings["ocr_full"] = time.perf_counter() - t

    # watermark lines = lines in the overlay region that look like overlay text
    x_min, y_min = cfg.watermark.crop_x0 * W, cfg.watermark.crop_y0 * H
    wm_lines = [ln for ln in lines if ln.box[0] >= x_min and ln.box[1] >= y_min and is_watermark_line(ln.text)]
    wm_lines += [ln for ln in lines if ln not in wm_lines and ln.box[1] >= cfg.watermark.fallback_y0 * H
                 and is_watermark_line(ln.text)]
    wm = parse_watermark([ln.text for ln in sorted(wm_lines, key=lambda ln: ln.box[1])])
    if not wm.task_id:
        # second try: OCR the overlay corner at 2x
        t = time.perf_counter()
        crop = img.crop((int(x_min), int(y_min), W, H))
        crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
        crop_lines = ocr.read_lines(np.asarray(crop))
        wm2 = parse_watermark([ln.text for ln in sorted(crop_lines, key=lambda ln: ln.box[1])])
        if wm2.readable:
            wm = wm2
        timings["ocr_watermark_retry"] = time.perf_counter() - t
    wm_box = None
    if wm_lines:
        wm_box = (min(ln.box[0] for ln in wm_lines), min(ln.box[1] for ln in wm_lines),
                  max(ln.box[2] for ln in wm_lines), max(ln.box[3] for ln in wm_lines))
    rec["watermark"] = {k: v for k, v in asdict(wm).items()}
    rec["watermark"]["readable"] = wm.readable
    rec["watermark"]["box"] = wm_box

    eq_lines = [ln for ln in lines if ln not in wm_lines]
    cands = parse_equipment_lines([ln.text for ln in eq_lines])
    rec["ocr_lines"] = [{"text": ln.text, "conf": round(ln.conf, 3), "box": ln.box} for ln in eq_lines]
    rec["candidates"] = asdict(cands)

    t = time.perf_counter()
    rec["barcodes"] = _barcodes(arr, cfg.photo.barcode_upscale)
    timings["barcode"] = time.perf_counter() - t

    rec["photo_type"], rec["photo_type_signs"] = _photo_type(cands, [b for b in rec["barcodes"] if "text" in b])

    # files for the model: resized copy + crops of the text that decides things
    t = time.perf_counter()
    out = Path(out_dir)
    (out / "model").mkdir(parents=True, exist_ok=True)
    small = img.copy()
    small.thumbnail((cfg.photo.model_copy_long_side, cfg.photo.model_copy_long_side))
    model_copy = out / "model" / (p.stem + ".jpg")
    small.save(model_copy, quality=90)
    rec["model_copy"] = str(model_copy)
    rec["model_copy_size"] = list(small.size)
    crops = []
    for ln in eq_lines:
        kind = None
        if any(s["text"] == ln.text for s in cands.serials):
            kind = "serial"
        elif any(a["text"] == ln.text for a in cands.breaker_amps):
            kind = "breaker"
        elif any(pl["text"] == ln.text for pl in cands.plates):
            kind = "plate"
        elif any(c["text"] == ln.text for c in cands.ct_ratios):
            kind = "ct"
        if kind:
            name = f"{p.stem}_{kind}_{len(crops)}.jpg"
            crops.append({"kind": kind, "text": ln.text,
                          "path": _crop(img, ln.box, cfg.photo.crop_pad, out / "crops" / name)})
    rec["crops"] = crops
    timings["write_copies"] = time.perf_counter() - t
    timings["total"] = time.perf_counter() - t0
    rec["timings_s"] = {k: round(v, 3) for k, v in timings.items()}
    rec["ocr_engine"] = ocr.engine_name()
    return rec
