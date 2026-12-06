import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from html import escape

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

STORE_URL = os.getenv("STORE_URL", "http://localhost:8001").rstrip("/")
ANALYZER_URL = os.getenv("ANALYZER_URL", "http://localhost:8002").rstrip("/")
DATABASE_PATH = os.getenv("DATABASE_PATH", "storage/gateway.db")
Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ВышBuild — API Gateway", version="1.0.0",
              description="Единая точка входа: приём сдач, синхронная оркестрация Store и Analyze, аналитика.")


def connect():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


@app.on_event("startup")
def initialize_database():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS submissions (
            id TEXT PRIMARY KEY, student TEXT NOT NULL, assignment_id TEXT NOT NULL,
            artifact_id TEXT NOT NULL, filename TEXT NOT NULL, size_bytes INTEGER NOT NULL,
            submitted_at TEXT NOT NULL, status TEXT NOT NULL, report_id TEXT,
            error TEXT
        )""")


@app.get("/health", tags=["service"])
def health():
    return {"service": "gateway", "status": "ok"}


@app.get("/api/health/dependencies", tags=["service"])
async def dependency_health():
    result = {}
    async with httpx.AsyncClient(timeout=3.0) as client:
        for name, url in (("store", STORE_URL), ("analyzer", ANALYZER_URL)):
            try:
                response = await client.get(f"{url}/health")
                result[name] = "ok" if response.is_success else "unavailable"
            except httpx.RequestError:
                result[name] = "unavailable"
    return {"gateway": "ok", "dependencies": result}


@app.post("/api/submissions", status_code=201, tags=["submissions"])
async def create_submission(
    student: str = Form(..., min_length=1, description="ФИО или имя студента"),
    assignment_id: str = Form(..., min_length=1, description="Идентификатор задания, например DZ-3"),
    file: UploadFile = File(..., description="Исходный файл или ZIP-архив проекта"),
):
    student = student.strip()
    assignment_id = assignment_id.strip()
    if not student or not assignment_id:
        raise HTTPException(status_code=422, detail="Поля student и assignment_id не должны быть пустыми.")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Загруженный файл пустой.")

    submission_id = str(uuid.uuid4())
    filename = Path(file.filename or "submission.bin").name
    submitted_at = datetime.now(timezone.utc).isoformat()

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            store_response = await client.post(
                f"{STORE_URL}/artifacts",
                files={"file": (filename, content, file.content_type or "application/octet-stream")},
            )
            store_response.raise_for_status()
            artifact = store_response.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"File Storing Service отклонил файл: {exc.response.text[:300]}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="File Storing Service недоступен. Сдача не была принята.")

    with connect() as db:
        db.execute("INSERT INTO submissions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (submission_id, student, assignment_id, artifact["artifact_id"], filename,
                    artifact["size_bytes"], submitted_at, "ANALYSIS_PENDING", None, None))

    analysis_payload = {
        "submission_id": submission_id, "assignment_id": assignment_id,
        "student": student, "artifact_id": artifact["artifact_id"],
        "filename": filename, "size_bytes": artifact["size_bytes"],
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            analysis_response = await client.post(f"{ANALYZER_URL}/analyze", json=analysis_payload)
            analysis_response.raise_for_status()
            report = analysis_response.json()
    except httpx.HTTPStatusError as exc:
        message = f"File Analysis Service вернул ошибку: {exc.response.text[:300]}"
        with connect() as db:
            db.execute("UPDATE submissions SET status = ?, error = ? WHERE id = ?",
                       ("ANALYSIS_ERROR", message, submission_id))
        raise HTTPException(status_code=502, detail={
            "message": "Файл сохранён, но анализ не завершился.", "submission_id": submission_id,
            "artifact_id": artifact["artifact_id"], "state": "ANALYSIS_ERROR", "cause": message,
        })
    except httpx.RequestError:
        message = "File Analysis Service недоступен. Файл сохранён, анализ не выполнен."
        with connect() as db:
            db.execute("UPDATE submissions SET status = ?, error = ? WHERE id = ?",
                       ("ANALYSIS_UNAVAILABLE", message, submission_id))
        raise HTTPException(status_code=503, detail={
            "message": message, "submission_id": submission_id,
            "artifact_id": artifact["artifact_id"], "state": "ANALYSIS_UNAVAILABLE",
        })

    with connect() as db:
        db.execute("UPDATE submissions SET status = ?, report_id = ? WHERE id = ?",
                   (report["status"], report["report_id"], submission_id))

    return {"submission_id": submission_id, "student": student, "assignment_id": assignment_id,
            "submitted_at": submitted_at, "artifact": artifact, "build_report": report}


@app.get("/api/submissions", tags=["submissions"])
def list_submissions(assignment_id: str | None = None):
    with connect() as db:
        if assignment_id:
            rows = db.execute("SELECT * FROM submissions WHERE assignment_id = ? ORDER BY submitted_at DESC",
                              (assignment_id,)).fetchall()
        else:
            rows = db.execute("SELECT * FROM submissions ORDER BY submitted_at DESC").fetchall()
    return {"total": len(rows), "submissions": [dict(row) for row in rows]}



@app.get("/api/submissions/{submission_id}", tags=["submissions"])
async def get_submission(submission_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Сдача не найдена.")

    result = dict(row)

    if row["report_id"]:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{ANALYZER_URL}/reports/{row['report_id']}")
                response.raise_for_status()
                result["build_report"] = response.json()

        except httpx.HTTPStatusError as exc:
            result["report_error"] = (
                f"File Analysis Service вернул ошибку "
                f"HTTP {exc.response.status_code}."
            )

        except httpx.RequestError:
            result["report_error"] = "File Analysis Service временно недоступен."

    return result



@app.get("/api/assignments/{assignment_id}/reports", tags=["analytics"])
async def assignment_reports(assignment_id: str):
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{ANALYZER_URL}/reports/assignment/{assignment_id}")
            response.raise_for_status()
            summary = response.json()
    except httpx.HTTPStatusError:
        raise HTTPException(status_code=502, detail="Не удалось получить отчёты от File Analysis Service.")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="File Analysis Service недоступен. Аналитика временно недоступна.")
    with connect() as db:
        rows = db.execute("SELECT id, student, submitted_at, status, filename FROM submissions WHERE assignment_id = ? ORDER BY submitted_at DESC",
                          (assignment_id,)).fetchall()
    summary["submissions"] = [dict(row) for row in rows]
    summary["without_report"] = sum(row["status"] in {"ANALYSIS_ERROR", "ANALYSIS_UNAVAILABLE", "ANALYSIS_PENDING"} for row in rows)
    return summary


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard():
    with connect() as db:
        recent = db.execute("SELECT student, assignment_id, filename, submitted_at, status FROM submissions ORDER BY submitted_at DESC LIMIT 100").fetchall()
    submissions = [dict(row) for row in recent]
    total_count = len(submissions)
    success_count = sum(item["status"] == "SUCCESS" for item in submissions)
    failed_count = sum(item["status"] == "FAILED" for item in submissions)
    attention_count = total_count - success_count - failed_count
    rows = "".join(
        f"<tr><td>{escape(item['student'])}</td><td>{escape(item['assignment_id'])}</td>"
        f"<td>{escape(item['filename'])}</td><td><span class='status {('green' if item['status']=='SUCCESS' else ('red' if item['status']=='FAILED' else 'yellow'))}'>"
        f"{escape(item['status'])}</span></td><td>{escape(item['submitted_at'][:19].replace('T',' '))}</td></tr>"
        for item in submissions
    ) or "<tr><td colspan='5' class='empty'>Пока нет загруженных работ. Отправьте первую сдачу через Swagger.</td></tr>"
    return f"""<!doctype html><html lang='ru'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
    <title>ВышBuild — сводка</title><style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f3f6fa;color:#17243a;font:15px -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}}
    header{{background:#17365d;color:white;padding:28px max(24px,calc((100% - 1100px)/2))}}h1{{margin:0 0 6px;font-size:30px}}header p{{margin:0;color:#d9e6f5}}
    main{{max-width:1100px;margin:28px auto;padding:0 20px}}.top{{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}}
    a{{color:#1e5b9b;text-decoration:none;font-weight:600}}.panel{{background:white;border:1px solid #e1e8f0;border-radius:14px;padding:20px;margin-top:18px;box-shadow:0 4px 16px #17365d0a}}
    table{{width:100%;border-collapse:collapse;margin-top:12px}}th,td{{padding:13px 10px;text-align:left;border-bottom:1px solid #edf1f5}}th{{color:#65758b;font-size:12px;text-transform:uppercase}}
    .metrics{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-top:18px}}.metric{{background:white;border:1px solid #e1e8f0;border-radius:12px;padding:16px}}.metric strong{{display:block;font-size:26px;margin-top:5px}}.metric span{{color:#65758b;font-size:13px}}
    .status{{display:inline-block;border-radius:20px;padding:5px 10px;font-size:12px;font-weight:700}}.green{{background:#e2f5e9;color:#19713b}}.red{{background:#fde8e7;color:#a52a25}}.yellow{{background:#fff2cf;color:#8b6500}}.empty{{text-align:center;color:#718096;padding:30px}}
    .links{{display:flex;gap:18px;flex-wrap:wrap}}@media(max-width:650px){{table{{font-size:12px}}th,td{{padding:9px 5px}}.metrics{{grid-template-columns:1fr}}}}
    </style></head><body><header><h1>ВышBuild</h1><p>Проверка сдач домашних работ «на сборку»</p></header><main>
    <div class='top'><div><h2>Сводка сдач</h2><p>Последние загруженные работы и результаты эвристической проверки.</p></div>
    <div class='links'><a href='/docs'>Swagger API</a><a href='/openapi.json'>OpenAPI JSON</a></div></div>
    <section class='metrics'><div class='metric'><span>Всего сдач (последние 100)</span><strong>{total_count}</strong></div><div class='metric'><span>Проверка пройдена</span><strong style='color:#19713b'>{success_count}</strong></div><div class='metric'><span>Неуспешные / требуют внимания</span><strong style='color:#a52a25'>{failed_count + attention_count}</strong></div></section>
    <section class='panel'><div class='links'><strong>SUCCESS</strong> — проверка пройдена <strong>FAILED</strong> — проверка не пройдена <strong>ANALYSIS_UNAVAILABLE</strong> — анализ недоступен</div>
    <table><thead><tr><th>Студент</th><th>Задание</th><th>Файл</th><th>Результат</th><th>Дата</th></tr></thead><tbody>{rows}</tbody></table></section>
    </main></body></html>"""
