# ClinicOS — карта проекта для быстрого поиска

> Карта обновляется по фактически проверенным маршрутам. При работе агент читает только относящиеся к задаче разделы и файлы.

## Что реализовано и где искать

| Задача / компонент | Стартовый маршрут | Что уже известно |
|---|---|---|
| Реестр актов и watchlist | `src/regulations/` | SQLAlchemy модели и хранение |
| Нормативный каталог и импорт | `src/regulations/infrastructure/models.py`, `src/regulations/infrastructure/legal_import.py`, `src/regulations/legal_act_catalog.json`, `src/cli.py`, `src/api/app.py` | Общие карточки актов, редакции текстов, ссылки на оригиналы, ссылки на статьи в карточке акта и подтверждённые правовые связи. При старте API каталог синхронизируется без сети; тексты первоначально загружаются только для актов с официальным URL. Фоновый backend-процесс раз в неделю повторно сверяет каталог и доступные оригиналы; новую редакцию сохраняет при изменении хэша. `clinicos regulations import` поддерживает dry-run, акт, категорию и JSON-отчёт; загрузка сверяет robots.txt, ограничивает официальные хосты, распознаёт кодировку HTML и повторно извлекает текст из сохранённого оригинала. |
| Проверка источника | `src/api/routes/source_checks.py`, `src/regulations/application.py`, `SourceCheckRow` | Авторизованный API запускает и возвращает отдельные задачи; `GET /api/source-checks?limit=&offset=` отдаёт историю запусков с периодом, состоянием и безопасной пользовательской сводкой. Внутренние коды исключений, URL запросов и диагностическая JSON-сводка не выдаются. Отменённые служебные запуски показываются как отменённые без учёта найденного счётчика. Обработка идёт по дням с фиксацией прогресса; временные сетевые ошибки страницы повторяются до трёх попыток; при окончательном сбое сохраняется курсор последнего успешного дня и статус ошибки; незавершённые проверки возобновляются после перезапуска. Backend lifespan также запускает недельную проверку |
| Порт источника | `src/regulations/ports.py` | `LegalSourcePort`; fixture и официальный адаптер реализуют один контракт |
| Fixture-адаптер | `src/regulations/infrastructure/source_fixture.py` | Локальные JSON, офлайн |
| Адаптер официальных публикаций | `src/regulations/infrastructure/source_pravo.py` | По-дневный архив `/documents` с пагинацией и сверкой счётчика. Совпадение с актом watchlist/каталога требует точной пары даты принятия и номера; общие категории и похожие слова не создают юридическую связь. Дополнительно допускаются узкие федеральные публикации Минздрава с клиническим предметом; региональные и общие кадровые, финансовые, пожарные и санитарные темы без точной ссылки остаются вне сохранённых публикаций. Запуск API ограничен 31 календарным днём, временные сетевые ошибки страницы повторяются; после ошибки сохраняется курсор последнего успешно обработанного дня. Автоматический source check не вызывает LLM; ручной анализ запускается явным `POST /api/publications/{id}/retry`. Отбор ограничивает загруженный корпус и не доказывает полноту портала. |
| PDF/OCR и предварительный анализ связи | `src/regulations/infrastructure/document_processing.py`, `src/regulations/clinic_workflow.py` | Предварительный отбор при импорте внутренних документов учитывает точные ссылки, темы и категории, сохраняет обязательные профильные кандидаты вне лимита вторичных совпадений; передаёт модельные карточки с реквизитами, причиной отбора и указанием пробелов в названии/статусе/тексте. Результаты `potentially_applicable`, `needs_review` и `irrelevant`, точные цитаты и регулируемые процессы сохраняются в `ClinicDocumentVersionRow.regulatory_analysis_result` и `ClinicDocumentRegulatoryLinkRow`; отсутствующий результат не трактуется как отрицательный. Для `external_permit` выполняются только правила, без LLM. |
| Документы клиники, предложения и решения | `src/regulations/clinic_workflow.py`; DOCX операции — `src/regulations/infrastructure/docx_files.py` | При анализе публикации актуальная версия документа попадает на проверку через прямую, потенциальную или неопределённую связь; исключённые связи не маршрутизируются. Отдельный структурированный impact-этап сохраняет акт, публикацию, версию документа, изменённое положение, фрагмент и основание в `PublicationRow.source_metadata.document_impacts`. Только `affected` с совпавшими проверенными цитатами и допустимым видом основания вызывает существующую подготовку DOCX-предложения; `not_affected` и `needs_review` не создают предложения. `external_permit` может получить оценку, но никогда не передаётся на редактирование. Watchlist не используется как условие связи. |
| React UI | `../ClinicOS_frontend/src/`, `../ClinicOS_frontend/vite.config.ts` | Отдельный соседний React/TypeScript проект с главной, мониторингом, документами, согласованием и каталогом нормативных актов; каталог показывает русские подписи категорий, карточки актов и связанные данные. В dev режиме Vite на `127.0.0.1:5173` проксирует `/api` в backend на `127.0.0.1:8000`. `npm ci` устанавливает зависимости; `npm run build` создаёт bundle в `../ClinicOS_frontend/dist`. |
| Backend HTTP API | `src/api/app.py`, routers в `src/api/routes/`; HTTP entry point — `src/main.py`, команда запуска — `uv run clinicos serve` | FastAPI app factory, resource routers, bearer-аутентификация на бизнес API, request schemas и exception handlers; OpenAPI в `/openapi.json`, Swagger UI в `/docs`. В lifespan API запускается еженедельное обновление нормативного каталога и архива публикаций без LLM. Frontend не раздаётся; по умолчанию bind `127.0.0.1`. |
| Авторизация и разделение клиник | `src/api/authentication.py`, `src/api/routes/auth.py`, `src/regulations/infrastructure/models.py`, `migrations/versions/0006_auth_organizations.py`, `0007_unlimited_auth_sessions.py` | CLI создаёт владельца организации без открытой регистрации и два демонстрационных аккаунта. Bearer-сессии хранятся хэшированными, не истекают автоматически и отзываются при logout. Бизнес API требует токен; документы, версии, файлы и предложения ограничены `organization_id`, а нормативные акты и публикации общие. |
| Docker Compose | `Dockerfile`, `docker-compose.yml`, `.dockerignore` | Backend на Python 3.14 и PostgreSQL 17; миграции запускаются при старте backend-контейнера, OCR-инструменты включены в образ, БД и артефакты сохраняются в отдельных volumes. |
| Демо-данные | `clinicos demo seed` в `src/cli.py` | Идемпотентно добавляет № 736 и синтетическую политику клиники без данных пациентов |
| Офлайн E2E и DOCX-совместимость | `tests/test_offline_e2e.py`, `tests/test_change_review_e2e.py`, `tests/test_docx_files.py`, `tests/fixtures/docx/`, `scripts/replay_estiline_156_offline.py` | HTTP E2E проверяет публикацию № 659 и решение на детерминированных ответах. Скрипт воспроизводит сохранённый PDF № 156-ФЗ в отдельной БД, создаёт и утверждает синтетический комплект документов без live/платных запросов. LibreOffice round-trip пропускается, если LibreOffice недоступен |
| RouterAI live-проверка | `tests/integration/test_routerai_live.py`; отчёт последнего прогона — `local_tests/reports/routerai-final-659-2026-12-05.md` | Отдельный `CLINICOS_RUN_ROUTERAI_LIVE=1` включает одиночные live-проверки и полный двухэтапный прогон PDF № 659 → синтетический DOCX; требует `LLM_API_KEY` и `LLM_MODEL`; не запускается в обычном pytest. Сценарии и артефакты записываются в `local_tests/reports/` |
| Публикации и дедупликация | В `regulations`, поиск `Publication` | Есть нормализованное хранение |
| Неизменяемые снимки | В `regulations` / storage, поиск `sha256` | Content-addressed хранилище |
| SQLAlchemy | Найти `repository` внутри `src` | ORM/репозиторий есть |
| Миграции | `migrations/versions/` | `0001` базовые таблицы, `0002` состояние охвата, `0003` proposals, `0004` пути и SHA-256 DOCX, `0005` архив, `0006` пользователи/организации, `0007` неистекающие сессии, `0008` диапазон и возобновляемый прогресс source checks, `0009` каталог актов, `0010` статус проверки реквизитов, `0011` ссылки на статьи, `0012` нормативные связи документов, `0013` результат анализа нормативных связей по версии документа, `0014` DOCX-выходы в комплекте одного предложения, `0015` пользователь, принявший решение по предложению, `0016` история экспертных решений по влиянию |
| CLI / запуск | `src/cli.py`, `scripts/register-regulations-task.ps1` | `regulations check --source pravo`; скрипт регистрирует ежедневную задачу Windows Task Scheduler по запросу оператора; PostgreSQL advisory lock не допускает параллельную проверку источника |
| Тесты источника | `tests/test_pravo_source.py`, `tests/integration/test_pravo_source_live.py`, `tests/integration/test_postgres_regulations.py`, `tests/fixtures/legal_source/` | Офлайн-архивные ответы; live и PostgreSQL — отдельные opt-in проверки; E2E этапов OCR/анализа/решения — `tests/test_offline_e2e.py` |
| Конфигурация | `src/config.py`, `.env.example`, `pyproject.toml`, `uv.lock`, `alembic.ini`, `../ClinicOS_frontend/package.json`, `README.md` | Runtime-переменные backend читаются централизованным `Settings`; LLM-провайдер выбирается универсальными `LLM_*`. FastAPI dependencies получают настроенное хранилище из config; модули приложения напрямую окружение не читают. |
| Сводка и экспертная проверка влияния | `src/api/routes/dashboard.py`, `src/api/routes/impact_reviews.py`, `src/api/impact_reviews.py`, `src/regulations/infrastructure/models.py` | `GET /api/dashboard/overview` группирует очередь по публикациям и убирает результаты с `no_issue_found`; `GET/POST /api/impact-reviews/publications/{publication_id}[/{analysis_result_id}]` сохраняют решения по версии документа, отдают историю и проверяют организацию. `document_change_required` закрывается после принятия DOCX-предложения, `process_change_required` и `more_information_required` остаются незавершёнными. Таблица/миграция `document_impact_reviews` / `0016_document_impact_reviews`. |
| Нормативная база API | `src/api/routes/legal_acts.py`, `src/api/app.py`, `tests/test_legal_acts_api.py` | Авторизованные `GET /api/legal-acts` и `/summary` отдают каталог/фактические показатели, поиск по реквизитам и сохранённым текстам, фильтры, карточку, редакции, текст и безопасное скачивание оригинала, связи и публикации. Связанные документы и impacts ограничены `Principal.organization_id`; watchlist для чтения каталога не используется. |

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
| нормативная привязка и влияние на документы | `clinic_workflow.py`, `infrastructure/models.py`, `infrastructure/document_processing.py` | Кандидаты, доказательные цитаты и результаты влияния связаны с конкретной версией; `potentially_applicable`/`needs_review` инициируют оценку, но не подготовку правки. Сверяй тесты `test_document_regulatory_links.py`, `test_regulatory_impact_gate.py` и HTTP replay `test_change_review_e2e.py`. |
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

