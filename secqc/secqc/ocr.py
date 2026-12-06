"""OCR backends behind one function. RapidOCR (PP-OCR models in ONNX, CPU) is the default:
its wheel ships the models, so it installs offline. Tesseract is the fallback."""
from __future__ import annotations

import os
from dataclasses import dataclass

import numpy as np


@dataclass
class OcrLine:
    text: str
    conf: float
    box: tuple[int, int, int, int]   # x0, y0, x1, y1 in the coordinates of the image passed in

    def shifted(self, dx: int, dy: int) -> "OcrLine":
        x0, y0, x1, y1 = self.box
        return OcrLine(self.text, self.conf, (x0 + dx, y0 + dy, x1 + dx, y1 + dy))


_ENGINE = None
_NAME = None


def engine_name() -> str:
    _get()
    return _NAME or "none"


def _get():
    global _ENGINE, _NAME
    if _NAME is not None:
        return _ENGINE
    wanted = os.environ.get("SECQC_OCR", "rapidocr").lower()
    if wanted in ("rapidocr", "auto"):
        try:
            threads = int(os.environ.get("SECQC_OCR_THREADS", "0"))
            if threads:
                # one ONNX thread per worker process avoids oversubscription when many workers run
                import onnxruntime as ort
                import rapidocr_onnxruntime.utils as rutils

                class _Opts(ort.SessionOptions):
                    def __init__(self):
                        super().__init__()
                        self.intra_op_num_threads = threads
                        self.inter_op_num_threads = 1
                rutils.SessionOptions = _Opts                      # rapidocr_onnxruntime 1.2.x
                try:
                    import rapidocr_onnxruntime.utils.infer_engine as rie   # 1.3.x / 1.4.x
                    rie.SessionOptions = _Opts
                except ImportError:
                    pass
            from rapidocr_onnxruntime import RapidOCR
            _ENGINE, _NAME = RapidOCR(), "rapidocr"
            return _ENGINE
        except Exception:   # noqa: BLE001 - fall through to tesseract
            pass
    if wanted in ("rapidocr", "auto", "tesseract"):
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            _ENGINE, _NAME = pytesseract, "tesseract"
            return _ENGINE
        except Exception:   # noqa: BLE001
            pass
    _ENGINE, _NAME = None, "none"
    return None


def read_lines(img: np.ndarray) -> list[OcrLine]:
    """OCR an RGB numpy image. Returns [] when no engine is installed."""
    eng = _get()
    if eng is None or img.size == 0:
        return []
    if _NAME == "rapidocr":
        result, _ = eng(img)
        out = []
        for box, text, conf in result or []:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            out.append(OcrLine(str(text), float(conf), (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))))
        return out
    # tesseract: group words into lines
    data = eng.image_to_data(img, lang=os.environ.get("SECQC_TESS_LANG", "eng"), output_type=eng.Output.DICT)
    lines: dict[tuple, list[int]] = {}
    for i, word in enumerate(data["text"]):
        if word.strip() and float(data["conf"][i]) > 0:
            lines.setdefault((data["block_num"][i], data["par_num"][i], data["line_num"][i]), []).append(i)
    out = []
    for idx in lines.values():
        x0 = min(data["left"][i] for i in idx)
        y0 = min(data["top"][i] for i in idx)
        x1 = max(data["left"][i] + data["width"][i] for i in idx)
        y1 = max(data["top"][i] + data["height"][i] for i in idx)
        text = " ".join(data["text"][i] for i in idx)
        conf = sum(float(data["conf"][i]) for i in idx) / len(idx) / 100.0
        out.append(OcrLine(text, conf, (x0, y0, x1, y1)))
    return out
