"""MediLens AI service (FastAPI). The website's backend calls these endpoints.

Run:   uvicorn api.main:app --reload --port 8000
Docs:  open http://localhost:8000/docs in your browser to try every endpoint.
"""
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _load_env_file(path: Path) -> None:
    """Read settings such as MEDILENS_MODEL_URL from the project's .env file, so they do not have to be typed in every
    new terminal. Settings already set in the terminal win. The .env file is never committed (see .gitignore)."""
    import os
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(ROOT / ".env")
from medilens import local_model  # noqa: E402
from medilens.pipeline import RetakePhoto, explain_with_ai, extract_from_image, extract_from_pdf, extract_from_text, interpret  # noqa: E402

@asynccontextmanager
async def lifespan(_app):
    """High-end PC: load the GPU OCR models in the background at start-up, so the first photo is fast too."""
    from medilens import hardware
    if hardware.ocr_mode()[0] == "gpu":
        import threading
        from medilens import ocr_gpu
        threading.Thread(target=ocr_gpu.warm_up, daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan, title="MediLens AI Service", version="0.1.0",
              description="Reads English lab reports and explains results in Bangla. No external AI API is used.")

MAX_BYTES = 10 * 1024 * 1024


class TextIn(BaseModel):
    text: str


class ConfirmedTest(BaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    value: float
    printed_low: Optional[float] = None
    printed_high: Optional[float] = None


class InterpretIn(BaseModel):
    sex: Optional[Literal["male", "female"]] = None
    age: Optional[int] = None
    use_model: bool = True
    codes: Optional[List[str]] = None          # /explain: write only these (the website asks one at a time to show progress)
    tests: List[ConfirmedTest]


@app.get("/health")
def health():
    from medilens import hardware, ocr, ocr_gpu, ocr_vl
    ocr.rapid_available()
    return {"status": "ok", "fine_tuned_model": "on" if local_model.enabled() else "off (using rules and templates)",
            "ocr": {"pipeline": hardware.summary(),
                    "gpu_reader": dict(ocr_gpu.STATUS),
                    "vision_table_reader": {"on": ocr_vl.enabled(), **ocr_vl.STATUS},
                    "deep_learning_reader_installed": ocr.STATUS["rapid_installed"], "problem": ocr.STATUS["rapid_error"],
                    "last_photo_read_with": ocr.STATUS["last_engine"]}}


@app.post("/extract")
async def extract_image(file: UploadFile = File(...)):
    """Step 1: upload a JPG/PNG photo or a PDF of the report. Returns the values found, for the user to confirm."""
    if file.content_type not in ("image/jpeg", "image/png", "application/pdf"):
        raise HTTPException(400, "Please upload a JPG, PNG or PDF file.")
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(400, "File is larger than 10 MB.")
    try:
        if file.content_type == "application/pdf":
            return extract_from_pdf(data)
        return extract_from_image(data)
    except RetakePhoto as e:
        # 422 + code "retake": the website shows "please retake the photo" with tips, instead of an error.
        raise HTTPException(422, {"code": "retake", "message": str(e), "confidence": e.confidence, "engine": e.engine})
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/extract-text")
def extract_text(body: TextIn):
    """Step 1 (text version): paste report text instead of a photo."""
    return extract_from_text(body.text)


@app.post("/interpret")
def interpret_tests(body: InterpretIn):
    """Step 2: send the CONFIRMED values. Returns status, reasons, Bangla explanations and next step."""
    return interpret([t.model_dump() for t in body.tests], body.sex, body.age, body.use_model)


@app.post("/explain")
def explain_tests(body: InterpretIn):
    """Model-written Bangla explanations for the out-of-range values ({code: text}); slower, called in the background."""
    return {"explanations": explain_with_ai([t.model_dump() for t in body.tests], body.sex, body.age, body.codes)}
