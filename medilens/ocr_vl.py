"""Optional second reader for GPU PCs: a vision-language model reads the results TABLE from the photo.

Why: line OCR sometimes puts a value in the wrong row or splits a row in two; a vision model sees the table as a whole.
Risk: vision models can invent numbers. So nothing it says is trusted on its own (cross_check below):
  a value is kept only if the GPU OCR found a row with the SAME test name that contains the SAME number.
Everything else it returns is thrown away. The rules in extract_rules.py still parse, convert and validate every value.

The model runs locally behind any OpenAI-compatible server (Ollama, LM Studio, llama.cpp server, vLLM):
  MEDILENS_OCR_VL_URL=http://localhost:11434        (Ollama's address; /v1/chat/completions is added)
  MEDILENS_OCR_VL_MODEL=qwen2.5vl:7b                (empty = this reader is off)
Off by default; only used when hardware.ocr_mode() is "gpu".
"""
import base64
import json
import logging
import os
import re
import urllib.request
from typing import Optional

import cv2
import numpy as np

from .extract_rules import NUM, fix_ocr_digits, parse_line, split_name, to_float, _value_word_box
from .ocr import OcrLine

log = logging.getLogger("medilens")

STATUS = {"model": None, "error": None, "kept": None, "dropped": None}

PROMPT = """This is a photo of a medical lab report. Copy every row of the results table that has a numeric result.
Write one row per line, exactly in this form, with nothing else:
test name | result | unit | reference range
Rules: copy names and numbers EXACTLY as printed (keep commas and decimal points). Never calculate, round or guess.
If a cell is empty write -. Skip headings, patient details, signatures and comments."""


def config():
    return os.getenv("MEDILENS_OCR_VL_URL", "http://localhost:11434").rstrip("/"), os.getenv("MEDILENS_OCR_VL_MODEL", "").strip()


def enabled() -> bool:
    return bool(config()[1])


def _image_data_url(img: np.ndarray, max_side: int = 1600) -> str:
    h, w = img.shape[:2]
    if max(h, w) > max_side:
        s = max_side / max(h, w)
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()


def ask_model(img: np.ndarray) -> str:
    """The model's raw answer (table rows as text). Raises on network/server errors."""
    url, model = config()
    body = {"model": model, "temperature": 0, "max_tokens": 1500,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": _image_data_url(img)}}]}]}
    req = urllib.request.Request(f"{url}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    timeout = float(os.getenv("MEDILENS_OCR_VL_TIMEOUT", "60"))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]


def parse_answer(text: str) -> list:
    """Model text -> [(row text for the rule parser, raw result string)]. Markdown tables are accepted too."""
    rows = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0] or set(cells[0]) <= set("-: "):
            continue                                   # blank line or a markdown "---|---" divider
        cells = [("" if c == "-" else c) for c in cells] + ["", ""]
        name, result, unit, rng = cells[:4]
        if not re.search(r"\d", result):
            continue
        rows.append((f"{name} {result} {unit} {rng}".strip(), result))
    return rows


def _numbers(text: str) -> list:
    return [f for f in (to_float(n) for n in re.findall(NUM, fix_ocr_digits(text))) if f is not None]


def _row_for(code: str, ocr_lines: list) -> list:
    """OCR rows whose name part is this test."""
    out = []
    for line in ocr_lines:
        tokens = fix_ocr_digits(line.text).replace(":", " ").split()
        if len(tokens) >= 2 and split_name(tokens)[0] == code:
            out.append(line)
    return out


def cross_check(rows: list, ocr_lines: list) -> tuple:
    """Keep a model row only if an OCR row with the same test shows the same number. Returns (records, dropped)."""
    records, dropped, seen = [], [], set()
    for text, raw_result in rows:
        rec = parse_line(text, 0.95)
        if not rec or rec["code"] in seen:
            continue
        printed = _numbers(raw_result)
        ocr_rows = _row_for(rec["code"], ocr_lines)
        match = next((l for l in ocr_rows if printed and any(abs(printed[0] - n) < 1e-6 for n in _numbers(l.text))), None)
        if match is None:
            dropped.append(rec["code"])
            continue
        seen.add(rec["code"])
        if match.box:
            rec["box"] = [round(float(v), 4) for v in match.box]
            vb = _value_word_box(match.words, printed[0])
            rec["value_box"] = [round(float(v), 4) for v in vb] if vb else None
        rec["source"] = "vision model, confirmed by OCR"
        records.append(rec)
    return records, dropped


def read_table(img: np.ndarray, ocr_lines: list) -> Optional[list]:
    """Verified records from the vision model, or None when it is off or fails (the OCR reads are used alone)."""
    if not enabled():
        return None
    STATUS["model"] = config()[1]
    try:
        rows = parse_answer(ask_model(img))
    except Exception as e:
        STATUS["error"] = f"{type(e).__name__}: {e}"
        log.warning("Vision model table read failed: %s", e)
        return None
    records, dropped = cross_check(rows, ocr_lines)
    STATUS.update(error=None, kept=len(records), dropped=dropped)
    if dropped:
        log.info("Vision model values not confirmed by OCR (ignored): %s", dropped)
    return records


def lines_from_rows(rows: list) -> list:
    """For debugging: the model's rows as OcrLines."""
    return [OcrLine(text=t, confidence=0.95) for t, _ in rows]
