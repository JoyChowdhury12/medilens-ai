"""Decides which OCR pipeline this computer can run.

  "gpu"  high-end PC with an NVIDIA card (e.g. RTX 5070): large PP-OCRv5 server models on the GPU,
         plus an optional vision model that reads the report table (see ocr_gpu.py).
  "cpu"  any other PC: the light pipeline (RapidOCR mobile models on the CPU, Tesseract fallback) + rules.

Set MEDILENS_OCR_MODE=auto|gpu|cpu in .env to choose. "auto" (default) picks "gpu" only when an NVIDIA card with
enough memory is found AND onnxruntime can use CUDA; otherwise "cpu", so a low-end PC never needs anything new.
"""
import functools
import logging
import os
import shutil
import subprocess

log = logging.getLogger("medilens")

MIN_VRAM_MB = int(os.getenv("MEDILENS_GPU_MIN_VRAM_MB", "6000"))


@functools.lru_cache(maxsize=1)
def nvidia_gpu():
    """The first NVIDIA card as {"name", "vram_mb", "driver"}, or None. Uses nvidia-smi (comes with the driver)."""
    exe = shutil.which("nvidia-smi")
    if not exe and os.name == "nt":
        candidate = os.path.join(os.getenv("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe")
        exe = candidate if os.path.exists(candidate) else None
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout.strip().splitlines()
        name, vram, driver = [p.strip() for p in out[0].split(",")]
        return {"name": name, "vram_mb": int(float(vram)), "driver": driver}
    except Exception:
        return None


@functools.lru_cache(maxsize=1)
def onnx_gpu_providers() -> tuple:
    """GPU providers onnxruntime can use here ("TensorrtExecutionProvider", "CUDAExecutionProvider")."""
    try:
        import onnxruntime as ort
        ort.set_default_logger_severity(3)        # hide onnxruntime's harmless start-up warnings, keep errors
        if hasattr(ort, "preload_dlls"):          # onnxruntime-gpu: load CUDA/cuDNN installed with pip (nvidia-* packages)
            try:
                ort.preload_dlls()
            except Exception:
                pass
        available = ort.get_available_providers()
    except Exception:
        return ()
    return tuple(p for p in ("TensorrtExecutionProvider", "CUDAExecutionProvider") if p in available)


@functools.lru_cache(maxsize=1)
def ocr_mode() -> tuple:
    """("gpu" | "cpu", reason shown on /health)."""
    wanted = os.getenv("MEDILENS_OCR_MODE", "auto").strip().lower()
    if wanted == "cpu":
        return "cpu", "MEDILENS_OCR_MODE=cpu"
    gpu = nvidia_gpu()
    if not gpu:
        reason = "no NVIDIA GPU found"
    elif gpu["vram_mb"] < MIN_VRAM_MB:
        reason = f"{gpu['name']} has {gpu['vram_mb']} MB, needs {MIN_VRAM_MB} MB"
    elif "CUDAExecutionProvider" not in onnx_gpu_providers():
        reason = f"{gpu['name']} found, but onnxruntime-gpu is not installed (pip install -r requirements-gpu.txt)"
    else:
        return "gpu", f"{gpu['name']} ({gpu['vram_mb']} MB)"
    if wanted == "gpu":
        log.warning("MEDILENS_OCR_MODE=gpu but %s: using the CPU pipeline", reason)
    return "cpu", reason


def summary() -> dict:
    mode, reason = ocr_mode()
    return {"mode": mode, "reason": reason, "gpu": nvidia_gpu(), "onnx_gpu_providers": list(onnx_gpu_providers())}
