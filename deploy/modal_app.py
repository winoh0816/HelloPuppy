"""HelloPuppy API on Modal: the same FastAPI app as everywhere else, with the AI models (CLIP, YOLO, OCR) included.

Why Modal: photo verification needs about 1.1 GB of memory once CLIP and YOLO are loaded (1.5 GB peak), more than free
web hosts give (Render free: 512 MB). Modal bills per second only while a container runs and the Starter plan includes
$30 of compute a month, so a container that sleeps when nobody uses it costs nothing most of the time.

Deploy from the repository root (CI does the same on every merge to main, .github/workflows/modal.yml):
    modal deploy deploy/modal_app.py

Needs a Modal secret named "hellopuppy-db" with the Neon connection string as HELLOPUPPY_DATABASE_URL (the names in
DATABASE_URL_ALIASES work too). The frontend
(GitHub Pages) gets the printed https://...modal.run address through the HELLOPUPPY_API_BASE repository variable.
"""

from __future__ import annotations

import modal

FRONTEND_ORIGIN = "https://winoh0816.github.io"
MODEL_DIR = "/models"
DATABASE_URL_ALIASES = ("neonDB", "DATABASE_URL")  # accepted names in the secret besides HELLOPUPPY_DATABASE_URL

image = (
    modal.Image.debian_slim(python_version="3.12")
    # OpenCV (ultralytics, rapidocr) needs these system libraries
    .apt_install("libgl1", "libglib2.0-0")
    .add_local_file("backend/requirements.txt", "/build/requirements.txt", copy=True)
    .add_local_file("backend/requirements-detection.txt", "/build/requirements-detection.txt", copy=True)
    # CPU build of torch: several GB smaller than the CUDA build, and these containers have no GPU
    .run_commands("pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu "
                  "-r /build/requirements-detection.txt")
    .env({
        "HELLOPUPPY_MODEL_DIR": MODEL_DIR,
        "HELLOPUPPY_OCR_MODEL_DIR": f"{MODEL_DIR}/ocr",
        "HELLOPUPPY_WALK_MODEL": "/root/backend/models/walk_model.json",  # trained walk model, kept in git
        "YOLO_CONFIG_DIR": "/tmp/ultralytics",
        "HELLOPUPPY_FRONTEND_ORIGIN": FRONTEND_ORIGIN,
        "HELLOPUPPY_TRUST_PROXY": "1",
        # no persistent disk: photos are stored in PostgreSQL (backend/storage.py), large ones shrunk first
        "HELLOPUPPY_MEDIA_STORE": "db",
        "HELLOPUPPY_MEDIA_MAX_SIDE": "1600",
        "HELLOPUPPY_DB_POOL_SIZE": "5",
    })
    # The code, then the pretrained models baked into the image (downloaded once at build time, about 650 MB),
    # so a new container never waits for a download.
    .add_local_python_source("backend", copy=True)
    .add_local_file("backend/models/walk_model.json", "/root/backend/models/walk_model.json", copy=True)
    .run_commands("cd /root && python -m backend.tools.download_verification_models")
)

app = modal.App("hellopuppy-api", image=image)


@app.function(
    secrets=[modal.Secret.from_name("hellopuppy-db")],
    cpu=1.0,
    memory=3072,               # MiB: CLIP + YOLO + OCR loaded with room for peaks
    scaledown_window=600,      # stay up 10 minutes after the last request, then stop (and stop billing)
    timeout=300,
    max_containers=2,          # keeps the free monthly credit safe from a traffic spike
)
@modal.concurrent(max_inputs=16)
@modal.asgi_app()
def api():
    import os
    import threading

    # The secret may name the Neon address differently (this workspace's secret uses "neonDB").
    if not os.getenv("HELLOPUPPY_DATABASE_URL"):
        for name in DATABASE_URL_ALIASES:
            if os.getenv(name):
                os.environ["HELLOPUPPY_DATABASE_URL"] = os.environ[name]
                break
        else:
            raise RuntimeError("Modal secret 'hellopuppy-db' needs HELLOPUPPY_DATABASE_URL (the Neon connection string)")

    from backend import receipt, verification
    from backend.app import app as fastapi_app

    # Load the models in the background: login and other pages answer right away, and the first photo check only
    # waits for whatever is still loading (both loaders are thread-safe).
    threading.Thread(target=lambda: (verification.verifier.load(), receipt.reader.load()), daemon=True).start()
    return fastapi_app
