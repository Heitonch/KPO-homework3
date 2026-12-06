import os
import re
import sqlite3
import uuid
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

STORE_URL = os.getenv("STORE_URL", "http://localhost:8001").rstrip("/")
DATABASE_PATH = os.getenv("DATABASE_PATH", "storage/analyzer.db")
Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ВышBuild — File Analysis Service", version="1.0.0",
              description="Эвристическая проверка структуры проекта и хранение Build Report.")


class AnalyzeRequest(BaseModel):
    submission_id: str
    assignment_id: str
    student: str
    artifact_id: str
    filename: str
    size_bytes: int = Field(gt=0)


def connect():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


@app.on_event("startup")
def initialize_database():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS reports (
            id TEXT PRIMARY KEY, submission_id TEXT NOT NULL, assignment_id TEXT NOT NULL,
            student TEXT NOT NULL, artifact_id TEXT NOT NULL, filename TEXT NOT NULL,
            status TEXT NOT NULL, success INTEGER NOT NULL, details TEXT NOT NULL,
            checked_at TEXT NOT NULL
        )""")


@app.get("/health", tags=["service"])
def health():
    return {"service": "analyzer", "status": "ok"}


SOURCE_EXTENSIONS = {".py", ".cpp", ".c", ".h", ".hpp", ".java", ".kt", ".go", ".cs", ".js", ".ts", ".rs", ".rb", ".php", ".swift"}
ENTRY_NAMES = {"main.py", "main.cpp", "main.c", "main.java", "main.go", "program.cs", "index.js", "app.py",
               "package.json", "pom.xml", "build.gradle", "cargo.toml", "go.mod", "cmakelists.txt", "makefile",
               "pyproject.toml", "setup.py"}


def inspect_project(filename: str, content: bytes) -> tuple[bool, list[str]]:
    details: list[str] = []
    if len(content) == 0:
        return False, ["Файл пустой: размер составляет 0 байт."]

    files: list[str] = []
    if filename.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(BytesIO(content)) as archive:
                bad_member = archive.testzip()
                if bad_member:
                    return False, [f"ZIP-архив повреждён: ошибка чтения файла {bad_member}."]
                files = [item.filename for item in archive.infolist() if not item.is_dir()]
        except zipfile.BadZipFile:
            return False, ["Файл имеет расширение .zip, но не является корректным ZIP-архивом."]
        if not files:
            return False, ["Архив не содержит файлов."]
        details.append(f"ZIP-архив прочитан: найдено файлов — {len(files)}.")
    else:
        files = [filename]
        details.append("Загружен отдельный файл, а не ZIP-архив проекта.")

    readme_only = all(Path(name).name.lower() in {"readme", "readme.md", "readme.txt", "license", "license.txt"}
                      for name in files)
    if readme_only:
        return False, details + ["Архив содержит только документацию, без проекта."]

    source_files = [name for name in files if Path(name).suffix.lower() in SOURCE_EXTENSIONS]
    if not source_files:
        return False, details + ["Не найдены файлы с поддерживаемыми расширениями исходного кода."]
    details.append(f"Найдены исходные файлы: {len(source_files)}.")

    has_entry = any(Path(name).name.lower() in ENTRY_NAMES for name in files)
    if has_entry:
        details.append("Найдена типичная точка входа или конфигурационный файл проекта.")
    elif len(source_files) == 1 and not filename.lower().endswith(".zip"):
        details.append("Отдельный исходный файл принят как самостоятельная единица проверки.")
        has_entry = True
    else:
        details.append("Не найдена типичная точка входа (например, main.py, main.cpp, main.go или конфигурация сборки).")

    success = bool(source_files and has_entry)
    details.append("Эвристическая проверка пройдена." if success else "Эвристическая проверка не пройдена.")
    return success, details


@app.post("/analyze", status_code=201, tags=["analysis"])
async def analyze(request: AnalyzeRequest):
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(f"{STORE_URL}/artifacts/{request.artifact_id}/download")
            response.raise_for_status()
            content = response.content
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=404, detail="Артефакт для анализа не найден в Store.")
        raise HTTPException(status_code=502, detail="Store вернул ошибку при выдаче файла для анализа.")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="File Storing Service недоступен: анализ не выполнен.")

    success, details = inspect_project(request.filename, content)
    report_id = str(uuid.uuid4())
    checked_at = datetime.now(timezone.utc).isoformat()
    status = "SUCCESS" if success else "FAILED"
    with connect() as db:
        db.execute("INSERT INTO reports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (report_id, request.submission_id, request.assignment_id, request.student,
                    request.artifact_id, request.filename, status, int(success), "\n".join(details), checked_at))
    return {"report_id": report_id, "submission_id": request.submission_id,
            "assignment_id": request.assignment_id, "student": request.student,
            "artifact_id": request.artifact_id, "filename": request.filename,
            "status": status, "success": success, "details": details, "checked_at": checked_at}


def row_to_report(row):
    return {"report_id": row["id"], "submission_id": row["submission_id"],
            "assignment_id": row["assignment_id"], "student": row["student"],
            "artifact_id": row["artifact_id"], "filename": row["filename"],
            "status": row["status"], "success": bool(row["success"]),
            "details": row["details"].split("\n"), "checked_at": row["checked_at"]}


@app.get("/reports/{report_id}", tags=["reports"])
def get_report(report_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Отчёт не найден.")
    return row_to_report(row)


@app.get("/reports/assignment/{assignment_id}", tags=["reports"])
def get_assignment_reports(assignment_id: str):
    with connect() as db:
        rows = db.execute("SELECT * FROM reports WHERE assignment_id = ? ORDER BY checked_at DESC",
                           (assignment_id,)).fetchall()
    reports = [row_to_report(row) for row in rows]
    return {"assignment_id": assignment_id, "total": len(reports),
            "successful": sum(report["success"] for report in reports),
            "failed": sum(not report["success"] for report in reports), "reports": reports}
