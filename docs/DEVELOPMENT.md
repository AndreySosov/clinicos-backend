# Разработка ClinicOS

Корень `ClinicOS` является корнем Python-проекта. React frontend находится в соседнем самостоятельном проекте `../ClinicOS_frontend/`. Python-команды выполняются из корня `ClinicOS`, npm-команды — из `../ClinicOS_frontend/`. Требуются Python 3.14, `uv`, Node.js и npm.

## Установка и локальный запуск

```powershell
# Установить приложение и инструменты разработки из корня ClinicOS.
uv sync --python 3.14 --extra dev

# Создать корневой .env из шаблона, если локальные настройки ещё не заданы.
if (-not (Test-Path .env)) { Copy-Item .env.example .env }

# Создать или обновить локальную схему БД.
uv run clinicos db upgrade

# Добавить синтетическую клинику и нормативный акт для демо.
uv run clinicos demo seed

# Запустить backend API в первом окне PowerShell на http://127.0.0.1:8000.
uv run clinicos serve
```

## Backend и PostgreSQL через Docker Compose

Из корня проекта:

```powershell
# Собрать backend, запустить PostgreSQL и автоматически применить миграции.
docker compose up --build -d

# Добавить синтетические данные для демонстрации.
docker compose exec backend clinicos demo seed

# Посмотреть журнал backend.
docker compose logs -f backend
```

Swagger UI: `http://127.0.0.1:8000/docs`. Compose задаёт backend URL PostgreSQL внутри сети Compose и сохраняет БД и загруженные артефакты в отдельных именованных volumes. Пароль по умолчанию предназначен только для локального запуска; перед развёртыванием в общей среде задайте `POSTGRES_PASSWORD` в `.env`. `docker compose down` не удаляет volumes. Frontend запускается отдельно из `../ClinicOS_frontend/`.

Во втором окне PowerShell, начав из корня `ClinicOS`:

```powershell
# Перейти в отдельный frontend-проект.
Set-Location ..\ClinicOS_frontend

# Установить frontend-зависимости из lock-файла.
npm ci

# Запустить React на http://127.0.0.1:5173; Vite proxy направит /api в backend.
npm run dev
```

Для офлайн-тестов внешняя БД и LLM не требуются: обычные тесты используют SQLite in-memory и сохранённые фикстуры. Настройки БД, LLM и OCR задаются в корневом `.env`; не коммитьте его.

## Проверки

```powershell
# Из корня ClinicOS: выполнить все unit и offline HTTP E2E тесты.
uv run pytest

# Из корня ClinicOS: проверить полный путь сохранённого PDF -> предложение -> решение.
uv run pytest tests/test_offline_e2e.py -vv

# Из корня ClinicOS: проверить Python-код Ruff.
uv run ruff check .

# Перейти из корня ClinicOS в соседний frontend и проверить API-клиент React.
Set-Location ..\ClinicOS_frontend

# Выполнить unit-тесты frontend API-клиента.
npm test

# После изменений frontend проверить типы и production-сборку.
npm run build

# Вернуться в корень ClinicOS для следующих Python-команд.
Set-Location ..\ClinicOS
```

Live-проверка официального источника делает сетевой запрос, а тест PostgreSQL требует отдельную пустую тестовую БД. Эти проверки не запускаются обычным `uv run pytest`.

## Историческая проверка источника

`POST /api/source-checks` сохраняет задачу и быстро возвращает `202 Accepted` с ID. Проверяйте состояние запросом `GET /api/source-checks/{id}`; в ответе доступны `status`, `requested_from`, `requested_through`, `processed_through`, `coverage_through` и количество новых публикаций. `GET /api/source-checks/current` возвращает активную задачу после перезагрузки страницы. UI должен опрашивать endpoint по ID, пока статус `running`, и показывать итоговый `failed`/`incomplete_coverage` отдельно от успешного завершения.

Backend обходит период по дням и фиксирует данные после каждого успешно обработанного дня. После перезапуска незавершённая задача продолжает с первого дня после `processed_through`; дедупликация не даёт повторно сохранять публикации уже обработанных дней. Одновременно работает только одна проверка источника; второй запрос получает HTTP 409. Ошибка или неполный ответ портала останавливает задачу с видимым статусом, не стирая предыдущий прогресс и не заявляя об отсутствии изменений за непроверенные дни.

Это устраняет зависимость длительности проверки от HTTP-тайм-аута прокси. Отдельный день всё ещё ограничен тайм-аутами запросов портала и может завершиться ошибкой; после исправления источника задачу можно запустить снова на тот же период — сохранённые публикации будут дедуплицированы. Проверка источника автоматически сохраняет только отобранные публикации и не вызывает LLM; платный анализ запускается отдельно и вручную для выбранной публикации.

Для разового backfill на VPS можно выполнить CLI-команду в контейнере backend; это обходит HTTP-тайм-аут, но остаётся синхронным процессом и может вызвать настроенный LLM для найденных публикаций:

```powershell
# Выполнять на vps4ai после подтверждения, что предыдущая проверка завершилась.
sudo docker compose --project-directory /opt/clinicos -p clinicos `
  -f /opt/clinicos/compose.yml -f /opt/clinicos/compose.public.yml `
  exec backend clinicos regulations check --source pravo `
  --from-date 2026-06-01 --through-date 2026-06-01
```

Для первоначальной проверки публикации № 659 используйте дату архива `2026-06-01`. Не запускайте сразу многомесячный диапазон через интерактивный HTTP-интерфейс.

## Миграции

ORM-схема: `src/regulations/infrastructure/models.py`. Ревизии: `migrations/versions/`. При необходимости добавить ревизию выполняйте команду из корня `ClinicOS`:

```powershell
# Создать Alembic ревизию на основе изменений ORM-моделей; результат обязательно просмотреть.
uv run alembic revision --autogenerate -m "describe_schema_change"

# Применить все миграции к DATABASE_URL из корневого .env.
uv run clinicos db upgrade

# Проверить статус Alembic после миграции.
uv run alembic current
```

Перед завершением изменения схемы проверьте upgrade/downgrade и обновите `docs/DATA_CONTRACTS.md`. PostgreSQL интеграционные тесты запускайте только на отдельной пустой тестовой БД: они выполняют миграционный цикл и сохраняют синтетическую строку для проверки unique constraints. Не направляйте `CLINICOS_TEST_DATABASE_URL` на рабочую БД.

## Интеграционные проверки по запросу

```powershell
# Из корня ClinicOS: включить live-тесты источника; эти тесты используют сеть.
$env:CLINICOS_RUN_LIVE_SOURCE='1'
uv run pytest tests/integration/test_pravo_source_live.py -m integration -vv

# Из корня ClinicOS: включить PostgreSQL тесты после настройки отдельной пустой тестовой БД.
$env:CLINICOS_RUN_POSTGRES_TESTS='1'
uv run pytest tests/integration/test_postgres_regulations.py -m integration -vv
```

## Ограничения разработки

Не добавляйте пустые каталоги будущих модулей. Доменный код не должен импортировать SQLAlchemy или адаптеры. Ошибки получения источника должны сохранять состояние `failed`, а не `checked_no_changes`.
