import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

STORAGE_DIR = Path(os.getenv("STORAGE_DIR", "storage/artifacts"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "storage/store.db")
STORAGE_DIR.mkdir(parents=True, exist_ok=True)
Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ВышBuild — File Storing Service", version="1.0.0",
              description="Сервис сохранения и выдачи загруженных артефактов.")


def connect():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


@app.on_event("startup")
def initialize_database():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS artifacts (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, content_type TEXT,
            size_bytes INTEGER NOT NULL, path TEXT NOT NULL, created_at TEXT NOT NULL
        )""")


@app.get("/health", tags=["service"])
def health():
    return {"service": "store", "status": "ok"}


@app.post("/artifacts", status_code=201, tags=["artifacts"])
async def upload_artifact(file: Annotated[UploadFile, File(description="Файл с исходным кодом или ZIP-архив проекта")]):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Нельзя сохранить пустой файл (0 байт).")
    artifact_id = str(uuid.uuid4())
    safe_name = Path(file.filename or "submission.bin").name
    destination = STORAGE_DIR / f"{artifact_id}_{safe_name}"
    destination.write_bytes(content)
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with connect() as db:
            db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?)",
                       (artifact_id, safe_name, file.content_type, len(content), str(destination), created_at))
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return {"artifact_id": artifact_id, "filename": safe_name, "content_type": file.content_type,
            "size_bytes": len(content), "created_at": created_at,
            "download_url": f"/artifacts/{artifact_id}/download"}


@app.get("/artifacts/{artifact_id}", tags=["artifacts"])
def get_artifact_metadata(artifact_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Артефакт не найден.")
    return {"artifact_id": row["id"], "filename": row["filename"], "content_type": row["content_type"],
            "size_bytes": row["size_bytes"], "created_at": row["created_at"]}


@app.get("/artifacts/{artifact_id}/download", tags=["artifacts"])
def download_artifact(artifact_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
    if row is None or not Path(row["path"]).is_file():
        raise HTTPException(status_code=404, detail="Файл артефакта не найден.")
    return FileResponse(row["path"], filename=row["filename"], media_type="application/octet-stream")
