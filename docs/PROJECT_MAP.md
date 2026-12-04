# ClinicOS — карта проекта для быстрого поиска

> Карта обновляется по фактически проверенным маршрутам. При работе агент читает только относящиеся к задаче разделы и файлы.

## Что реализовано и где искать

| Задача / компонент | Стартовый маршрут | Что уже известно |
|---|---|---|
| Реестр актов и watchlist | `src/clinicos/regulations/` | SQLAlchemy модели и хранение |
| Проверка источника | В `regulations`, поиск `SourceCheck` | Есть журнал проверок |
| Порт источника | `src/clinicos/regulations/ports.py` | `LegalSourcePort`; fixture и официальный адаптер реализуют один контракт |
| Fixture-адаптер | `src/clinicos/regulations/infrastructure/source_fixture.py` | Локальные JSON, офлайн |
| Адаптер официальных публикаций | `src/clinicos/regulations/infrastructure/source_pravo.py` | По-дневный архив `/documents` с пагинацией и сверкой счётчика → неполный отбор кандидатов по реквизитам/органу/тематике → оригинальный PDF; курсор и дедупликация сохранены, анализ кандидатов в `document_processing.py`, результат требует review |
| PDF/OCR и предварительный анализ связи | `src/clinicos/regulations/infrastructure/document_processing.py` | `pdftotext` → Tesseract fallback (`rus+eng`) → поиск номеров в тексте → OpenAI-compatible JSON-клиент; `ROUTERAI_*` имеет приоритет, `LLM_*` — fallback. Передаются публикация, кандидатные акты, страничный контекст, упоминания и ограничения OCR/охвата; лимит 48 000 символов. Цитаты проверяются по заявленной странице, результат всегда `needs_review`; полного текста изменяемого акта нет. Дополнительно `tests/integration/test_routerai_live.py` — отдельный одинарный opt-in вызов |
| Документы клиники, предложения и решения | `src/clinicos/regulations/clinic_workflow.py`; DOCX операции — `src/clinicos/regulations/infrastructure/docx_files.py` | В запрос предложения включены текст внутреннего документа и цитаты источника. Структурированный результат включает `impact_status`, пояснение, before/proposed, основание, цитату и `needs_review`; неприменимые/неясные результаты сохраняются в `PublicationRow.source_metadata.document_impacts`, предложение не создаётся. |
| React UI | `../ClinicOS_frontend/src/`, `../ClinicOS_frontend/vite.config.ts` | Отдельный соседний React/TypeScript проект согласования; в dev режиме Vite на `127.0.0.1:5173` проксирует `/api` в backend на `127.0.0.1:8000`. `npm ci` устанавливает зависимости; `npm run build` создаёт bundle в `../ClinicOS_frontend/dist`. |
| Backend HTTP API | `src/clinicos/api/app.py`, routers в `src/clinicos/api/routes/`; запуск — `src/clinicos/web.py` через `clinicos serve` | FastAPI app factory, отдельные resource routers (publications/proposals/documents/source checks), request schemas, dependencies и exception handlers; OpenAPI в `/openapi.json`, Swagger UI в `/docs`. Сохраняет `/api/...` контракты и выдачу DOCX. Frontend не раздаётся; по умолчанию bind `127.0.0.1`; авторизации нет. |
| Демо-данные | `clinicos demo seed` в `src/clinicos/__main__.py` | Идемпотентно добавляет № 736 и синтетическую политику клиники без данных пациентов |
| Офлайн E2E полного решения | `tests/test_offline_e2e.py`, `tests/test_docx_files.py` | Сохранённый PDF № 659 → OCR → детерминированные ответы → HTTP загрузка/скачивание DOCX, утверждение, отклонение и файловая версия; проверки безопасной замены/форматирования; без сетевого LLM-вызова |
| RouterAI live-проверка | `tests/integration/test_routerai_live.py` | Отдельный `CLINICOS_RUN_ROUTERAI_LIVE=1` включает ровно один вызов анализатора по сохранённому PDF № 659; требует `ROUTERAI_API_KEY` и `ROUTERAI_MODEL`; не запускается в обычном pytest |
| Публикации и дедупликация | В `regulations`, поиск `Publication` | Есть нормализованное хранение |
| Неизменяемые снимки | В `regulations` / storage, поиск `sha256` | Content-addressed хранилище |
| SQLAlchemy | Найти `repository` внутри `src/clinicos` | ORM/репозиторий есть |
| Миграции | `migrations/versions/` | `0001` базовые таблицы, `0002` состояние охвата, `0003` proposals, `0004` пути и SHA-256 DOCX в версиях и предложениях |
| CLI / запуск | `src/clinicos/__main__.py`, `scripts/register-regulations-task.ps1` | `regulations check --source pravo`; скрипт регистрирует ежедневную задачу Windows Task Scheduler по запросу оператора; PostgreSQL advisory lock не допускает параллельную проверку источника |
| Тесты источника | `tests/test_pravo_source.py`, `tests/integration/test_pravo_source_live.py`, `tests/integration/test_postgres_regulations.py`, `tests/fixtures/legal_source/` | Офлайн-архивные ответы; live и PostgreSQL — отдельные opt-in проверки; E2E этапов OCR/анализа/решения — `tests/test_offline_e2e.py` |
| Конфигурация | `src/clinicos/config.py`, `pyproject.toml`, `uv.lock`, `alembic.ini`, `../ClinicOS_frontend/package.json`, `README.md` | Runtime-переменные backend читаются централизованным `Settings`; RouterAI приоритетен, `LLM_*` fallback. FastAPI dependencies получают настроенное хранилище из config; модули приложения напрямую окружение не читают. |

**Не реализовано/не подтверждено:** независимое доказательство полноты публикаций портала и предварительного отбора, автоматическое подтверждение юридических связей, редактирование PDF/универсальная поддержка DOCX, авторизация и изоляция нескольких клиник, реальный запрос LLM-провайдеру. Правка DOCX поддерживает только однозначный непрерывный фрагмент внутри одного `w:t`. OCR № 659 и поиск № 736 реально выполнены; офлайн E2E использует детерминированный ответ, не live-провайдера. Не ищи код прочих компонентов как уже существующий.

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
| официальный источник | `src/clinicos/regulations/ports.py`, `infrastructure/source_pravo.py`, `application.py` | `tests/test_pravo_source.py`; live: `tests/integration/test_pravo_source_live.py`; PostgreSQL: `tests/integration/test_postgres_regulations.py`; исследование: `docs/LEGAL_SOURCE_RESEARCH.md` |
| потенциальные связи нормативных актов | `source_pravo.py`, `application.py`, `infrastructure/document_processing.py` | Предварительный отбор неполный; текст извлекается из кандидатов; упоминания ищутся по номеру, локальный LLM сохраняет предложение с проверяемыми цитатами; связь всегда `needs_review`. Ограничения: `docs/LEGAL_SOURCE_RESEARCH.md` |
| дубликат публикации | publication repository | unique constraints, тест повтора |
| повреждённый первоисточник | storage и SHA-256 | тест неизменяемости |
| юридический diff | модели актов/редакций | точные локаторы, нормативная фикстура |
| новую таблицу | соответствующая ORM-модель | её миграция и DB-тесты |
| CLI | CLI-файл в `src/clinicos` | вызываемый сервис, CLI-тест |
| DOCX | `src/clinicos/regulations/infrastructure/docx_files.py`, `clinic_workflow.py` | Ограниченный PoC редактуры; тесты в `tests/test_docx_files.py`, HTTP загрузка/скачивание в `src/clinicos/web.py` |

## Адресный поиск (PowerShell)

```powershell
# Найти файлы модуля regulations (из корня репозитория).
rg --files src/clinicos/regulations
# Найти порт и запись проверки источника.
rg -n 'LegalSourcePort|SourceCheck' src/clinicos/regulations
# Найти CLI и точку запуска приложения.
rg --files src/clinicos -g '__main__.py' -g '*cli*.py'
# Найти тематические тесты backend.
rg --files tests -g '*regulation*' -g '*source*'
# Просмотреть изменённые пути.
git diff --name-only
```

Расширяй поиск постепенно: известный файл → подкаталог → модуль → `src/clinicos`. Не начинай с `rg ... .` или рекурсивного чтения всего проекта.

## Будущие модули (пока только проектируются)

- `organizations` — клиника и подтверждённые свойства.
- `compliance` — требования, применимость, связи с процессами.
- `documents` — внутренние документы, DOCX/PDF и версии.
- `change_cases` — подготовленные изменения, утверждение и аудит.
- HR, коммуникации, SOnline, полноценный RBAC и универсальный workflow — вне текущего PoC.

**Обновление карты:** изменился путь/точка входа/порт/адаптер — исправь одну соответствующую строку в том же изменении. Существенное архитектурное решение — отдельный ADR. Обычный багфикс не требует обновления карты.

