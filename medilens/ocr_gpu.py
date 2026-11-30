"""High-end OCR for PCs with an NVIDIA GPU (used when hardware.ocr_mode() is "gpu").

Reader: RapidOCR 3 running the large PaddleOCR models (PP-OCRv5 *server* or PP-OCRv6 *medium*) through
onnxruntime-gpu on CUDA. Every line keeps its box and confidence, so "Where we read it" works exactly as before.
The text boxes are grouped into table rows by the same code as the CPU reader (ocr.read_lines_rapid).

Install on the GPU PC:  pip install -r requirements-gpu.txt
Choose the models with MEDILENS_OCR_GPU_MODEL = v5-server (default) | v6-medium.
"""
import logging
import os
import threading

import numpy as np

log = logging.getLogger("medilens")

_ENGINE = None
_LOCK = threading.Lock()          # one engine shared by all requests; CUDA sessions are not built twice
STATUS = {"model": None, "error": None, "device": None}

MODELS = {
    # name: (det version, det size, rec version, rec size, language)
    "v5-server": ("PP-OCRv5", "server", "PP-OCRv5", "server", "ch"),   # ch models read English + digits best
    "v6-medium": ("PP-OCRv6", "medium", "PP-OCRv6", "medium", "ch"),     # "ch" = the v6 multi-language models
}


def available() -> bool:
    try:
        import rapidocr  # noqa: F401
        return True
    except Exception as e:
        STATUS["error"] = f"rapidocr not installed: {e!r}"
        return False


def _build():
    from rapidocr import ModelType, OCRVersion, RapidOCR
    from . import hardware
    if "CUDAExecutionProvider" not in hardware.onnx_gpu_providers():     # also loads the pip-installed CUDA DLLs
        raise RuntimeError("onnxruntime-gpu cannot use CUDA on this PC")
    name = os.getenv("MEDILENS_OCR_GPU_MODEL", "v5-server")
    det_v, det_t, rec_v, rec_t, lang = MODELS.get(name, MODELS["v5-server"])
    params = {
        "Global.log_level": "warning",
        "Global.text_score": 0.3,                # keep faint text, same as the CPU reader
        "Global.max_side_len": 2600,
        "EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy": "kSameAsRequested",   # no doubling: less VRAM
        "Det.ocr_version": OCRVersion(det_v), "Det.model_type": ModelType(det_t), "Det.lang_type": lang,
        "Rec.ocr_version": OCRVersion(rec_v), "Rec.model_type": ModelType(rec_t), "Rec.lang_type": lang,
        "Det.box_thresh": 0.3, "Det.unclip_ratio": 1.8,
        "Det.limit_type": "max", "Det.limit_side_len": int(os.getenv("MEDILENS_OCR_GPU_DET_SIDE", "1600")),
        # ^ longest side the detector sees. Larger pages overflow the GPU memory and get ~50x slower (9 s vs 0.1 s at 1600).
        "Rec.rec_batch_num": 32,                 # many lines per GPU call
        "Global.use_cls": False,                 # reports are upright; the deskew in ocr.py handles small tilt
        "EngineConfig.onnxruntime.use_cuda": True,
        # EXHAUSTIVE (the default) re-tunes for every new image size: seconds per photo. HEURISTIC is fast from the start.
        "EngineConfig.onnxruntime.cuda_ep_cfg.cudnn_conv_algo_search": "HEURISTIC",
    }
    engine = RapidOCR(params=params)
    STATUS["model"], STATUS["device"] = name, "cuda"
    return engine


def engine():
    global _ENGINE
    with _LOCK:
        if _ENGINE is None:
            _ENGINE = _build()
    return _ENGINE


def _as_v1(img: np.ndarray):
    """Run the GPU engine and return results in the old RapidOCR 1.x shape [(box, text, score)], None,
    so ocr.read_lines_rapid can group them into rows unchanged."""
    out = engine()(img)
    if out is None or getattr(out, "boxes", None) is None or out.txts is None:
        return [], None
    return [(b.tolist(), t, float(s)) for b, t, s in zip(out.boxes, out.txts, out.scores)], None


def read_lines_gpu(img: np.ndarray, width: int = 2000) -> list:
    """GPU read of the photo as OcrLines (with boxes). Same row grouping and tilt handling as the CPU reader."""
    from .ocr import read_lines_rapid
    lines = read_lines_rapid(img, width, engine=_as_v1)
    STATUS["error"] = None
    return lines


def warm_up():
    """Load the models onto the GPU at start-up, so the first photo is not slow. Errors are only logged."""
    try:
        import cv2
        page = np.full((200, 600, 3), 255, np.uint8)
        cv2.putText(page, "Haemoglobin 12.5 g/dL", (20, 110), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 2)
        read_lines_gpu(page, width=600)
    except Exception as e:
        STATUS["error"] = f"warm-up failed: {e!r}"
        log.exception("GPU OCR warm-up failed")
