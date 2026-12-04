# ClinicOS

ClinicOS — демонстрационный продукт для мониторинга нормативных публикаций, подготовки предложений по изменению внутренних документов и согласования человеком.

## Структура

- `src/`, `tests/`, `migrations/`, `pyproject.toml` — Python-приложение, тесты, миграции и конфигурация.
- `../ClinicOS_frontend/` — отдельный соседний проект React + TypeScript и конфигурация Node.
- `docs/` — общая документация и карта проекта.
- `AGENTS.md`, `ARCHITECTURE.md` — правила работы и целевая архитектура.

## Первый запуск на Windows

Нужны Python 3.12, `uv`, Node.js и npm. Frontend и backend запускаются в отдельных окнах PowerShell.

```powershell
# Команды Python выполняются из корня ClinicOS, где расположены pyproject.toml и uv.lock.

# Установить приложение и dev-инструменты (pytest, Ruff) в окружение uv.
uv sync --extra dev

# Создать корневой локальный .env из безопасного шаблона, не перезаписывая существующие настройки.
if (-not (Test-Path .env)) { Copy-Item .env.example .env }

# Применить миграции к DATABASE_URL из .env.
uv run python -m clinicos db upgrade

# Добавить синтетическую клинику и нормативный акт для демонстрации.
uv run python -m clinicos demo seed

# Запустить только backend API на http://127.0.0.1:8000.
uv run python -m clinicos serve
```

HTTP API описано через OpenAPI: Swagger UI доступен по `http://127.0.0.1:8000/docs`, схема — `http://127.0.0.1:8000/openapi.json`. `clinicos serve` запускает FastAPI через Uvicorn; frontend по-прежнему запускается отдельно.

Во втором окне PowerShell из корня `ClinicOS`:

```powershell
# Перейти в отдельный React frontend.
Set-Location ..\ClinicOS_frontend

# Установить frontend-зависимости из package-lock.json.
npm ci

# Запустить frontend на http://127.0.0.1:5173; Vite proxy отправит /api запросы в backend на порт 8000.
npm run dev
```

Откройте `http://127.0.0.1:5173`. Для проверки production-сборки из `ClinicOS_frontend/` выполните:

```powershell
# Собрать отдельные статические файлы frontend в ClinicOS_frontend/dist.
npm run build
```

Backend — только API и скачивание файлов, по умолчанию слушает loopback. Он не раздаёт frontend и не формирует HTML. Для PDF-обработки требуются Poppler (`pdftotext`, `pdftoppm`) и Tesseract с языками `rus` и `eng`. Текущая конфигурация RouterAI: `ROUTERAI_API_KEY`, `ROUTERAI_BASE_URL`, `ROUTERAI_MODEL` в корневом `.env`. Для другого OpenAI-совместимого провайдера очистите эти значения и используйте `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`. Офлайн-тесты не делают сетевых/платных вызовов.

Для production разместите `../ClinicOS_frontend/dist` на статическом web-сервере и настройте reverse proxy `/api` на backend. Локальный dev proxy Vite предназначен для разработки и не заменяет production-конфигурацию.

## Демонстрация

1. Выполните `uv run python -m clinicos demo seed` из корня `ClinicOS`: добавятся watchlist постановления № 736 и синтетическая политика без данных пациентов.
2. Откройте frontend на `http://127.0.0.1:5173`. Для проверки источника используйте `POST /api/source-checks` с датами периода.
3. Проверьте извлечение текста, найденные упоминания, статус анализа и цитаты. Ошибка LLM-конфигурации отображается отдельно.
4. Подготовьте предложение по документу, проверьте источник и фрагменты «было / предлагается / основание».
5. Примите или отклоните предложение. Принятие создаст новую версию DOCX, исходная версия останется в истории.

Правка DOCX ограничена одним точным непрерывным фрагментом в одном Word `w:t`; сложные документы нужно проверить вручную. Источник и анализ требуют проверки сотрудником, автоматического юридического утверждения нет.

## Команды разработки

Python-команды выполняются из корня `ClinicOS`; frontend-команды — из соседнего `../ClinicOS_frontend/`.

```powershell
# Выполнить unit и offline HTTP E2E тесты на SQLite.
uv run pytest

# Запустить только офлайн E2E со сквозным сценарием документов.
uv run pytest tests/test_offline_e2e.py -vv

# Опционально: один платный запрос анализа PDF № 659 к RouterAI.
# Выполнять только после явного разрешения владельца ключа; результат не утверждает акт.
$env:CLINICOS_RUN_ROUTERAI_LIVE = "1"
uv run pytest tests/integration/test_routerai_live.py -m integration -q -s
Remove-Item Env:CLINICOS_RUN_ROUTERAI_LIVE

# Проверить Python-код форматно-статическим линтером.
uv run ruff check .

# Перейти из ClinicOS в отдельный соседний проект frontend.
Set-Location ..\ClinicOS_frontend

# Проверить API-клиент frontend.
npm test

# Проверить типы и production-сборку frontend.
npm run build

# Вернуться в корень ClinicOS для следующих Python-команд.
Set-Location ..\ClinicOS

# Посмотреть доступные акты watchlist.
uv run python -m clinicos regulations list

# Повторно обработать публикации с ошибками извлечения/анализа.
uv run python -m clinicos regulations review --retry
```

Подробные команды для миграций, интеграционных проверок и источника приведены в [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) и [`docs/LEGAL_SOURCE_RESEARCH.md`](docs/LEGAL_SOURCE_RESEARCH.md).

## Документация

- [Архитектура](ARCHITECTURE.md)
- [Реализованный функционал и ограничения](docs/IMPLEMENTATION.md)
- [Карта кода](docs/PROJECT_MAP.md)
- [Руководство разработки](docs/DEVELOPMENT.md)
- [Исследование источника публикаций](docs/LEGAL_SOURCE_RESEARCH.md)
