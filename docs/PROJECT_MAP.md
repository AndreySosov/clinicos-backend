# ClinicOS — карта проекта для быстрого поиска

> Карта обновляется по фактически проверенным маршрутам. При работе агент читает только относящиеся к задаче разделы и файлы.

## Что реализовано и где искать

| Задача / компонент | Стартовый маршрут | Что уже известно |
|---|---|---|
| Реестр актов и watchlist | `src/regulations/` | SQLAlchemy модели и хранение |
| Проверка источника | `src/api/routes/source_checks.py`, `src/regulations/application.py`, `SourceCheckRow` | HTTP-запуск возвращает ID фоновой задачи; период обрабатывается по дням с фиксацией прогресса; GET по ID возвращает статус; незавершённые проверки возобновляются после перезапуска |
| Порт источника | `src/regulations/ports.py` | `LegalSourcePort`; fixture и официальный адаптер реализуют один контракт |
| Fixture-адаптер | `src/regulations/infrastructure/source_fixture.py` | Локальные JSON, офлайн |
| Адаптер официальных публикаций | `src/regulations/infrastructure/source_pravo.py` | По-дневный архив `/documents` с пагинацией и сверкой счётчика → неполный отбор кандидатов по реквизитам/органу/тематике → оригинальный PDF; курсор и дедупликация сохранены, анализ кандидатов в `document_processing.py`, результат требует review |
| PDF/OCR и предварительный анализ связи | `src/regulations/infrastructure/document_processing.py` | `pdftotext` → Tesseract fallback (`rus+eng`) → поиск номеров в тексте → OpenAI-compatible JSON-клиент; используются универсальные `LLM_*`, Base URL по умолчанию — OpenAI (`https://api.openai.com/v1`). Передаются публикация, кандидатные акты, страничный контекст, упоминания и ограничения OCR/охвата; лимит 48 000 символов. Цитаты проверяются по заявленной странице; `source_facts` содержат процитированные положения, даты и официальные ссылки; историческое сравнение явно помечается неполным, если редакция не предоставлена. Ошибки LLM сохраняют безопасный диагностический код без API-ключа и тела ответа. |
| Документы клиники, предложения и решения | `src/regulations/clinic_workflow.py`; DOCX операции — `src/regulations/infrastructure/docx_files.py` | Второй LLM-этап получает полные `source_facts`, цитаты и ограничение исторического сравнения. После успешного анализа новой публикации CLI и HTTP-проверка автоматически оценивают активные связанные документы; pending DOCX-кандидат создаётся только при `requires_change` и подтверждённом основании. `potentially_affected` сохраняется для проверки человеком без кандидата; автоматического утверждения нет. Общая ссылка на действующие правила не признаётся устаревшей. Неопределённые результаты хранятся в `PublicationRow.source_metadata.document_impacts`. |
| React UI | `../ClinicOS_frontend/src/`, `../ClinicOS_frontend/vite.config.ts` | Отдельный соседний React/TypeScript проект согласования; в dev режиме Vite на `127.0.0.1:5173` проксирует `/api` в backend на `127.0.0.1:8000`. `npm ci` устанавливает зависимости; `npm run build` создаёт bundle в `../ClinicOS_frontend/dist`. |
| Backend HTTP API | `src/api/app.py`, routers в `src/api/routes/`; HTTP entry point — `src/main.py`, команда запуска — `uv run clinicos serve` | FastAPI app factory, resource routers, bearer-аутентификация на бизнес API, request schemas и exception handlers; OpenAPI в `/openapi.json`, Swagger UI в `/docs`. Frontend не раздаётся; по умолчанию bind `127.0.0.1`. |
| Авторизация и разделение клиник | `src/api/authentication.py`, `src/api/routes/auth.py`, `src/regulations/infrastructure/models.py`, `migrations/versions/0006_auth_organizations.py`, `0007_unlimited_auth_sessions.py` | CLI создаёт владельца организации без открытой регистрации и два демонстрационных аккаунта. Bearer-сессии хранятся хэшированными, не истекают автоматически и отзываются при logout. Бизнес API требует токен; документы, версии, файлы и предложения ограничены `organization_id`, а нормативные акты и публикации общие. |
| Docker Compose | `Dockerfile`, `docker-compose.yml`, `.dockerignore` | Backend на Python 3.14 и PostgreSQL 17; миграции запускаются при старте backend-контейнера, OCR-инструменты включены в образ, БД и артефакты сохраняются в отдельных volumes. |
| Демо-данные | `clinicos demo seed` в `src/cli.py` | Идемпотентно добавляет № 736 и синтетическую политику клиники без данных пациентов |
| Офлайн E2E и DOCX-совместимость | `tests/test_offline_e2e.py`, `tests/test_change_review_e2e.py`, `tests/test_docx_files.py`, `tests/fixtures/docx/` | HTTP E2E проверяет общий текст без номера (без предложения) и прямую ссылку на отменённые Правила № 736 (кандидат, accept/reject и версии) на детерминированных ответах; источники № 659 — `tests/fixtures/llm/verified_659_source_analysis.json`. Saved RouterAI replay — `tests/fixtures/llm/routerai_live_659.json`. LibreOffice round-trip пропускается, если LibreOffice недоступен |
| RouterAI live-проверка | `tests/integration/test_routerai_live.py`; отчёт последнего прогона — `local_tests/reports/routerai-final-659-2026-12-05.md` | Отдельный `CLINICOS_RUN_ROUTERAI_LIVE=1` включает одиночные live-проверки и полный двухэтапный прогон PDF № 659 → синтетический DOCX; требует `LLM_API_KEY` и `LLM_MODEL`; не запускается в обычном pytest. Сценарии и артефакты записываются в `local_tests/reports/` |
| Публикации и дедупликация | В `regulations`, поиск `Publication` | Есть нормализованное хранение |
| Неизменяемые снимки | В `regulations` / storage, поиск `sha256` | Content-addressed хранилище |
| SQLAlchemy | Найти `repository` внутри `src` | ORM/репозиторий есть |
| Миграции | `migrations/versions/` | `0001` базовые таблицы, `0002` состояние охвата, `0003` proposals, `0004` пути и SHA-256 DOCX, `0005` архив, `0006` пользователи/организации, `0007` неистекающие сессии, `0008` диапазон и возобновляемый прогресс source checks |
| CLI / запуск | `src/cli.py`, `scripts/register-regulations-task.ps1` | `regulations check --source pravo`; скрипт регистрирует ежедневную задачу Windows Task Scheduler по запросу оператора; PostgreSQL advisory lock не допускает параллельную проверку источника |
| Тесты источника | `tests/test_pravo_source.py`, `tests/integration/test_pravo_source_live.py`, `tests/integration/test_postgres_regulations.py`, `tests/fixtures/legal_source/` | Офлайн-архивные ответы; live и PostgreSQL — отдельные opt-in проверки; E2E этапов OCR/анализа/решения — `tests/test_offline_e2e.py` |
| Конфигурация | `src/config.py`, `.env.example`, `pyproject.toml`, `uv.lock`, `alembic.ini`, `../ClinicOS_frontend/package.json`, `README.md` | Runtime-переменные backend читаются централизованным `Settings`; LLM-провайдер выбирается универсальными `LLM_*`. FastAPI dependencies получают настроенное хранилище из config; модули приложения напрямую окружение не читают. |

**Не реализовано/не подтверждено:** независимое доказательство полноты публикаций портала и предварительного отбора, автоматическое подтверждение юридических связей, редактирование PDF/универсальная поддержка DOCX, полнота исторических редакций и устойчивость качества live-анализа. Авторизация пока не включает саморегистрацию, приглашения, восстановление пароля и ограничение частоты попыток входа. Реальный двухэтапный вызов RouterAI по № 659 выполнен; он обнаружил связь с № 736, но содержит замечания по цитате, основанию и полноте анализа — см. отчёт выше. Офлайн E2E по-прежнему использует детерминированные ответы. Не ищи код прочих компонентов как уже существующий.

## Документация

| Путь | Когда читать |
|---|---|
| `AGENTS.md` | Всегда: правила агента |
| `docs/PROJECT_MAP.md` | Всегда: нужный маршрут |
| `README.md` | Структура репозитория и первый запуск обоих приложений |
| `ARCHITECTURE.md` | Изменение границы модуля / целевого решения — нужный раздел |
| `docs/ADR-001-modular-monolith.md` | Вопрос монолита, независимости Call Intelligence, границ |
| `docs/ADR-NNN-*.md` | Только относящийся к задаче ADR |
| `docs/IMPLEMENTATION.md` | Уточнить статус фактической реализации |
| `docs/DEVELOPMENT.md` | Команды для backend, frontend и проверок |
| `docs/NEXT_STEPS.md` | План следующего среза |

## Типовые маршруты

| Если задача про… | Открыть сначала | Проверить затем |
|---|---|---|
| watchlist | его доменные модели/сервис в `regulations` | целевые тесты, repository |
| официальный источник | `src/regulations/ports.py`, `infrastructure/source_pravo.py`, `application.py` | `tests/test_pravo_source.py`; live: `tests/integration/test_pravo_source_live.py`; PostgreSQL: `tests/integration/test_postgres_regulations.py`; исследование: `docs/LEGAL_SOURCE_RESEARCH.md` |
| потенциальные связи нормативных актов | `source_pravo.py`, `application.py`, `infrastructure/document_processing.py` | Предварительный отбор неполный; текст извлекается из кандидатов; упоминания ищутся по номеру, локальный LLM сохраняет предложение с проверяемыми цитатами; связь всегда `needs_review`. Ограничения: `docs/LEGAL_SOURCE_RESEARCH.md` |
| дубликат публикации | publication repository | unique constraints, тест повтора |
| повреждённый первоисточник | storage и SHA-256 | тест неизменяемости |
| юридический diff | модели актов/редакций | точные локаторы, нормативная фикстура |
| новую таблицу | соответствующая ORM-модель | её миграция и DB-тесты |
| CLI | CLI-файл в `src` | вызываемый сервис, CLI-тест |
| DOCX | `src/regulations/infrastructure/docx_files.py`, `clinic_workflow.py` | Ограниченный PoC редактуры; тесты в `tests/test_docx_files.py`, HTTP загрузка/скачивание в `src/api/routes/documents.py` |

## Адресный поиск (PowerShell)

```powershell
# Найти файлы модуля regulations (из корня репозитория).
rg --files src/regulations
# Найти порт и запись проверки источника.
rg -n 'LegalSourcePort|SourceCheck' src/regulations
# Найти CLI и точку запуска приложения.
rg --files src -g '__main__.py' -g '*cli*.py'
# Найти тематические тесты backend.
rg --files tests -g '*regulation*' -g '*source*'
# Просмотреть изменённые пути.
git diff --name-only
```

Расширяй поиск постепенно: известный файл → подкаталог → модуль → `src`. Не начинай с `rg ... .` или рекурсивного чтения всего проекта.

## Будущие модули (пока только проектируются)

- `organizations` — клиника и подтверждённые свойства.
- `compliance` — требования, применимость, связи с процессами.
- `documents` — внутренние документы, DOCX/PDF и версии.
- `change_cases` — подготовленные изменения, утверждение и аудит.
- HR, коммуникации, SOnline, полноценный RBAC и универсальный workflow — вне текущего PoC.

**Обновление карты:** изменился путь/точка входа/порт/адаптер — исправь одну соответствующую строку в том же изменении. Существенное архитектурное решение — отдельный ADR. Обычный багфикс не требует обновления карты.

