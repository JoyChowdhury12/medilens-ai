"""Tests for the two OCR pipelines (CPU and GPU). The GPU tests are skipped on PCs without a working GPU setup."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from medilens import hardware, ocr_vl, pipeline
from medilens.ocr import OcrLine

SAMPLE = ROOT / "samples" / "monthly" / "month1_may_2026.png"


def _ocr_rows():
    return [OcrLine("Haemoglobin 9.2 L g/dL 12.0 - 15.5", 0.95, box=(0.1, 0.30, 0.9, 0.32),
                    words=[("Haemoglobin", (0.1, 0.30, 0.3, 0.32)), ("9.2", (0.4, 0.30, 0.45, 0.32))]),
            OcrLine("Platelet Count 296 K/µL 150 - 450", 0.95, box=(0.1, 0.40, 0.9, 0.42), words=[])]


# ---------- mode switch ----------
def test_cpu_mode_can_be_forced(monkeypatch):
    monkeypatch.setenv("MEDILENS_OCR_MODE", "cpu")
    hardware.ocr_mode.cache_clear()
    try:
        assert hardware.ocr_mode()[0] == "cpu"
    finally:
        hardware.ocr_mode.cache_clear()


def test_no_gpu_means_cpu(monkeypatch):
    monkeypatch.setenv("MEDILENS_OCR_MODE", "gpu")
    monkeypatch.setattr(hardware, "nvidia_gpu", lambda: None)
    hardware.ocr_mode.cache_clear()
    try:
        mode, reason = hardware.ocr_mode()
        assert mode == "cpu" and "no NVIDIA GPU" in reason
    finally:
        hardware.ocr_mode.cache_clear()


# ---------- vision model answer ----------
def test_parse_markdown_and_plain_rows():
    rows = ocr_vl.parse_answer("| Test | Result | Unit | Range |\n|---|---|---|---|\n| Haemoglobin | 9.2 | g/dL | 12.0 - 15.5 |\n"
                               "Remarks | - | - | -\nPlatelet Count | 2,96,000 | /cumm | 1,50,000 - 4,50,000")
    assert rows[0] == ("Haemoglobin 9.2 g/dL 12.0 - 15.5", "9.2")
    assert rows[1][1] == "2,96,000"
    assert len(rows) == 2                    # header and the row without a number are skipped


def test_cross_check_keeps_confirmed_and_drops_invented_values():
    rows = [("Haemoglobin 9.2 g/dL 12.0 - 15.5", "9.2"),        # same number in the OCR row: kept
            ("Platelet Count 999 K/µL 150 - 450", "999"),       # OCR row says 296: dropped
            ("HbA1c 6.1 % 4.0 - 5.6", "6.1")]                    # no OCR row for this test at all: dropped
    records, dropped = ocr_vl.cross_check(rows, _ocr_rows())
    assert [r["code"] for r in records] == ["hemoglobin"]
    assert records[0]["value"] == 9.2 and records[0]["box"] and records[0]["value_box"]
    assert set(dropped) == {"platelets", "hba1c"}


def test_vision_reader_off_by_default(monkeypatch):
    monkeypatch.delenv("MEDILENS_OCR_VL_MODEL", raising=False)
    assert ocr_vl.read_table(None, []) is None


def test_vision_vote_breaks_tie(monkeypatch):
    """Two OCR reads disagree (9.2 vs 9.7); the vision read confirms 9.2, so 9.2 wins."""
    a = [dict(pipeline.extract_from_text("Haemoglobin 9.2 g/dL 12.0 - 15.5")["tests"][0], _w=2.0)]
    b = [dict(pipeline.extract_from_text("Haemoglobin 9.7 g/dL 12.0 - 15.5")["tests"][0], _w=2.0)]
    vision, _ = ocr_vl.cross_check([("Haemoglobin 9.2 g/dL 12.0 - 15.5", "9.2")], _ocr_rows())
    vision[0]["_w"] = pipeline.WEIGHTS["vision"]
    merged = pipeline.merge_records(a, b, vision)
    assert merged[0]["value"] == 9.2


# ---------- GPU reader (only where it runs) ----------
gpu = pytest.mark.skipif(hardware.ocr_mode()[0] != "gpu", reason="no working GPU OCR setup on this PC")


@gpu
def test_gpu_reader_reads_sample_with_boxes():
    import cv2
    from medilens import ocr_gpu
    lines = ocr_gpu.read_lines_gpu(cv2.imread(str(SAMPLE)))
    hb = next(l for l in lines if l.text.startswith("Haemoglobin"))
    assert "9.2" in hb.text and hb.box


@gpu
def test_gpu_pipeline_extracts_sample():
    out = pipeline.extract_from_image(SAMPLE.read_bytes())
    values = {t["code"]: t["value"] for t in out["tests"]}
    assert values["hemoglobin"] == 9.2 and values["wbc"] == 7.8


# ---------- retake: too blurry or shaky to read ----------
def _fake_passes(engine, conf):
    def passes(_bytes):
        lines = [OcrLine("Haemoglobin 9.2 g/dL 12.0 - 15.5", conf), OcrLine("Total WBC Count 7.8 K/uL 4.0 - 11.0", conf)]
        return {"problems": []}, iter([(engine, lines), (engine, lines)])
    return passes


def test_retake_when_first_read_is_unsure(monkeypatch):
    monkeypatch.setattr(pipeline, "ocr_image_passes", _fake_passes("gpu", 0.6))
    with pytest.raises(pipeline.RetakePhoto) as e:
        pipeline.extract_from_image(b"photo")
    assert e.value.engine == "gpu" and e.value.confidence == 0.6


def test_no_retake_for_a_readable_photo(monkeypatch):
    monkeypatch.setattr(pipeline, "ocr_image_passes", _fake_passes("gpu", 0.95))
    out = pipeline.extract_from_image(b"photo")
    assert {t["code"] for t in out["tests"]} == {"hemoglobin", "wbc"}


def test_cpu_reader_has_its_own_limit(monkeypatch):
    monkeypatch.setattr(pipeline, "ocr_image_passes", _fake_passes("rapid", 0.72))   # fine for the CPU reader
    assert pipeline.extract_from_image(b"photo")["tests"]
    monkeypatch.setattr(pipeline, "ocr_image_passes", _fake_passes("tesseract", 0.3))  # Tesseract: no limit
    pipeline.extract_from_image(b"photo")


def test_api_answers_retake_with_422(monkeypatch):
    from fastapi.testclient import TestClient
    import api.main as main
    def blurry(_):
        raise pipeline.RetakePhoto(0.5, "gpu")
    monkeypatch.setattr(main, "extract_from_image", blurry)
    r = TestClient(main.app).post("/extract", files={"file": ("a.jpg", b"x", "image/jpeg")})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "retake"


@gpu
def test_shaky_sample_photo_gets_retake():
    import cv2
    from medilens.ocr import load_image
    img = load_image(SAMPLE.read_bytes())
    k = np.zeros((15, 15), np.float32); k[7, :] = 1 / 15        # 15 px sideways shake
    ok, buf = cv2.imencode(".jpg", cv2.filter2D(img, -1, k))
    with pytest.raises(pipeline.RetakePhoto):
        pipeline.extract_from_image(buf.tobytes())
