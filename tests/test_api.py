"""API tests: start the app in memory and call each endpoint."""
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from api.main import app  # noqa: E402

client = TestClient(app)


def test_health():
    assert client.get("/health").json()["status"] == "ok"


def test_extract_text_then_interpret():
    found = client.post("/extract-text", json={"text": "FBS 7.4 H mmol/L 3.9 - 6.1\nTSH 2.1 mIU/L 0.4-4.0"}).json()
    assert len(found["tests"]) == 2
    out = client.post("/interpret", json={"sex": "female", "tests": found["tests"]}).json()
    assert out["results"][0]["status"] == "high"
    assert out["summary_bn"]


def test_extract_rejects_wrong_file_type():
    r = client.post("/extract", files={"file": ("a.txt", b"hello", "text/plain")})
    assert r.status_code == 400


def test_extract_sample_image():
    sample = ROOT / "samples" / "sample_report.jpg"
    r = client.post("/extract", files={"file": ("r.jpg", sample.read_bytes(), "image/jpeg")})
    assert r.status_code == 200
    codes = {t["code"] for t in r.json()["tests"]}
    assert len(codes) >= 5


# ---------- is the fine-tuned model really there? ----------
def _tags(monkeypatch, models=None, fail=False):
    import io, json, urllib.request
    from medilens import local_model
    monkeypatch.setattr(local_model, "MODEL_URL", "http://localhost:11434")
    monkeypatch.setattr(local_model, "MODEL_NAME", "medilens-qwen")
    local_model._status_cache["at"] = -1e9
    def fake(url, timeout=0):
        if fail:
            raise OSError("connection refused")
        return io.BytesIO(json.dumps({"models": [{"name": n} for n in models]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return local_model


def test_model_off_when_not_installed(monkeypatch):
    lm = _tags(monkeypatch, models=[])
    on, reason = lm.status()
    assert not on and "not installed" in reason and not lm.enabled()


def test_model_on_when_installed(monkeypatch):
    lm = _tags(monkeypatch, models=["medilens-qwen:latest"])
    assert lm.status() == (True, "on: medilens-qwen")


def test_model_off_when_ollama_down(monkeypatch):
    lm = _tags(monkeypatch, fail=True)
    assert "not running" in lm.status()[1]
