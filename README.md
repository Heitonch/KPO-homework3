# ВышBuild

Серверная часть учебного CI-сервиса для приёма домашних работ и синхронной эвристической проверки их структуры.

## 1. Архитектура

Система состоит из трёх самостоятельно запускаемых HTTP-сервисов:

- **API Gateway (`gateway`, порт 8000)** — единственная точка входа для клиента. Принимает метаданные и файл, сохраняет сведения о сдаче, синхронно оркестрирует Store и Analyze, отдаёт отчёты и сводки.
- **File Storing Service (`store`, порт 8001)** — сохраняет загруженные файлы и метаданные артефактов, выдаёт метаданные и содержимое файла. Не анализирует содержимое и не хранит отчёты.
- **File Analysis Service (`analyzer`, порт 8002)** — получает артефакт из Store, выполняет эвристическую проверку, сохраняет Build Report и предоставляет отчёты. Не принимает пользовательские загрузки напрямую.

У каждого сервиса собственная SQLite-база и отдельный Docker volume. Файлы физически хранятся только в volume Store; отчёты — только в базе Analyze; сведения о сдачах — только в базе Gateway. Общей базы данных между сервисами нет.

### Схема взаимодействия

```text
                  POST /api/submissions (student, assignment, file)
    Client  -------------------------------------------------------------->
                                      Gateway
                                         |
                         1. POST /artifacts (multipart file)
                                         |
                                         v
                               File Storing Service
                                         |
                         artifact_id + metadata
                                         |
                                         v
                                      Gateway
                                         |
                         2. POST /analyze (submission metadata)
                                         |
                                         v
                               File Analysis Service
                                         |
                         3. GET /artifacts/{id}/download
                                         |
                                         v
                               File Storing Service
                                         |
                         file bytes       |
                                         v
                               File Analysis Service
                                         |
                         heuristic check + save report
                                         |
                         Build Report     |
                                         v
                                      Gateway
                                         |
                         response with submission,
                         artifact and build report
                                         v
                                       Client
```

Взаимодействие синхронное: Gateway ждёт ответ Store, затем вызывает Analyze и ждёт результат. Analyze синхронно получает файл у Store. Очереди и фоновые задачи не используются.

## 2. User flow

1. Студент отправляет `student`, `assignment_id` и файл в `POST /api/submissions` Gateway.
2. Gateway проверяет обязательные поля и то, что файл не пустой.
3. Gateway передаёт файл в Store (`POST /artifacts`). Store сохраняет его под уникальным ID, записывает метаданные в собственную БД и возвращает `artifact_id`.
4. Gateway сохраняет Submission у себя со статусом `ANALYSIS_PENDING`.
5. Gateway передаёт метаданные сдачи в Analyze (`POST /analyze`).
6. Analyze запрашивает байты артефакта у Store (`GET /artifacts/{artifact_id}/download`), выполняет проверку и сохраняет Build Report.
7. Analyze возвращает отчёт Gateway; Gateway связывает `report_id` со сдачей и возвращает клиенту идентификаторы и результат проверки.
8. Преподаватель получает отчёты и аналитику через `GET /api/assignments/{assignment_id}/reports`.

## 3. Алгоритм проверки

Это именно эвристическая проверка структуры, а не запуск компилятора. Произвольный код не исполняется.

Для ZIP-архива проверяются:

1. Файл непустой.
2. Архив открывается как ZIP и проходит проверку чтения содержимого (`testzip`).
3. В архиве есть файлы с поддерживаемыми расширениями исходного кода: `.py`, `.cpp`, `.c`, `.h`, `.hpp`, `.java`, `.kt`, `.go`, `.cs`, `.js`, `.ts`, `.rs`, `.rb`, `.php`, `.swift`.
4. Есть типичная точка входа или конфигурационный файл: например `main.py`, `main.cpp`, `main.go`, `Program.cs`, `index.js`, `package.json`, `pom.xml`, `Cargo.toml`, `go.mod`, `CMakeLists.txt`, `Makefile` или `pyproject.toml`.
5. Архив только с README/лицензией не считается проектом.

Отдельный непустой файл с поддерживаемым расширением можно отправить как самостоятельную единицу проверки. Проверка не гарантирует, что проект действительно компилируется; она даёт быстрый структурный сигнал, соответствующий учебному CI-lite.

Статусы Build Report:
- `SUCCESS` — эвристические проверки пройдены;
- `FAILED` — структура не прошла одну или несколько проверок.

Технические состояния Submission при сбое взаимодействия:
- `ANALYSIS_PENDING` — файл сохранён, анализ ожидается;
- `ANALYSIS_ERROR` — Analyze ответил ошибкой;
- `ANALYSIS_UNAVAILABLE` — Analyze недоступен.

## 4. Обработка отказов

- **Store недоступен до сохранения:** Gateway возвращает HTTP 503 с сообщением, что сдача не принята. Запись Submission не создаётся.
- **Store вернул ошибку:** Gateway возвращает HTTP 502 с пояснением от Store.
- **Analyze недоступен после сохранения файла:** Gateway сохраняет сдачу со статусом `ANALYSIS_UNAVAILABLE`, возвращает HTTP 503 и явно сообщает, что файл уже сохранён, но анализ не выполнен. В ответе остаются `submission_id` и `artifact_id`.
- **Analyze вернул ошибку:** Gateway сохраняет `ANALYSIS_ERROR` и возвращает HTTP 502 с идентификаторами уже сохранённой сдачи и артефакта.
- **Store недоступен для Analyze во время чтения файла:** Analyze возвращает понятную ошибку 503; Gateway преобразует её в понятный ответ об ошибке анализа.
- **Неизвестный артефакт/отчёт/сдача:** соответствующий сервис возвращает HTTP 404.

Gateway предоставляет `GET /api/health/dependencies` для проверки доступности обоих бизнес-сервисов.

## 5. API и документация

После запуска:

| Сервис | Swagger UI | OpenAPI |
|---|---|---|
| Gateway | http://localhost:8000/docs | http://localhost:8000/openapi.json |
| Store | http://localhost:8001/docs | http://localhost:8001/openapi.json |
| Analyze | http://localhost:8002/docs | http://localhost:8002/openapi.json |

Ключевые маршруты:

| Метод | Маршрут | Назначение |
|---|---|---|
| `POST` | `/api/submissions` | Принять сдачу, сохранить файл, синхронно запустить анализ |
| `GET` | `/api/submissions` | Список сдач; необязательный `assignment_id` |
| `GET` | `/api/submissions/{submission_id}` | Сведения о сдаче и её отчёт |
| `GET` | `/api/assignments/{assignment_id}/reports` | Отчёты и сводка по заданию |
| `GET` | `/api/health/dependencies` | Доступность Store и Analyze |
| `POST` | `/artifacts` (Store) | Сохранить артефакт |
| `GET` | `/artifacts/{artifact_id}` (Store) | Метаданные артефакта |
| `GET` | `/artifacts/{artifact_id}/download` (Store) | Скачать файл |
| `POST` | `/analyze` (Analyze) | Запустить анализ артефакта |
| `GET` | `/reports/{report_id}` (Analyze) | Получить отчёт |
| `GET` | `/reports/assignment/{assignment_id}` (Analyze) | Отчёты по заданию |

Postman-коллекция находится в `postman/VyshBuild.postman_collection.json`. В запросе Submit homework выберите свой ZIP-файл в поле `file`; после успешного запроса коллекция автоматически запомнит ID сдачи, артефакта и отчёта.

## 6. Визуализация

Gateway предоставляет HTML-панель на `http://localhost:8000/`. Она показывает сводные счётчики (всего сдач, успешно пройденные и требующие внимания), а также последние сдачи: студента, задание, имя файла, дату и цветной статус (`SUCCESS`, `FAILED` или техническое состояние). Отдельно доступен Swagger UI для интерактивного вызова API.

## 7. Запуск через Docker Compose

Нужны установленный и запущенный Docker Desktop (или Docker Engine с Compose).

Из корневой папки проекта:

```bash
docker compose up --build
```

В фоновом режиме:

```bash
docker compose up --build -d
```

Остановка:

```bash
docker compose down
```

Остановка с удалением сохранённых данных:

```bash
docker compose down -v
```

Последняя команда удаляет Docker volumes с загруженными артефактами, отчётами и сдачами. Не используй её, если хочешь сохранить демонстрационные данные.

## 8. Локальный запуск без Docker (для разработки)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

В отдельных окнах терминала из корневой папки проекта:

```bash
STORE_URL=http://localhost:8001 DATABASE_PATH=storage/store.db STORAGE_DIR=storage/artifacts uvicorn store.main:app --port 8001
```

```bash
STORE_URL=http://localhost:8001 DATABASE_PATH=storage/analyzer.db uvicorn analyzer.main:app --port 8002
```

```bash
STORE_URL=http://localhost:8001 ANALYZER_URL=http://localhost:8002 DATABASE_PATH=storage/gateway.db uvicorn gateway.main:app --port 8000
```

## 9. Тесты

Из корневой папки:

```bash
python3 -m unittest discover -s tests -v
```

Тесты проверяют пустой файл, повреждённый ZIP, архив только с README, отсутствие точки входа, корректный ZIP-проект и отдельный исходный файл.

## 10. Структура проекта

```text
vyshbuild/
├── analyzer/
│   ├── Dockerfile
│   └── main.py
├── gateway/
│   ├── Dockerfile
│   └── main.py
├── store/
│   ├── Dockerfile
│   └── main.py
├── tests/
│   └── test_analysis.py
├── postman/
│   └── VyshBuild.postman_collection.json
├── .gitignore
├── docker-compose.yml
├── README.md
└── requirements.txt
```
