# ClinicOS

ClinicOS — демонстрационный продукт для мониторинга нормативных публикаций, подготовки предложений по изменению внутренних документов и согласования человеком.

## Структура

- `src/`, `tests/`, `migrations/`, `pyproject.toml` — Python-приложение, тесты, миграции и конфигурация.
- `../ClinicOS_frontend/` — отдельный соседний проект React + TypeScript и конфигурация Node.
- `docs/` — общая документация и карта проекта.
- `AGENTS.md`, `ARCHITECTURE.md` — правила работы и целевая архитектура.

## Первый запуск на Windows

Нужны Python 3.14, `uv`, Node.js и npm. Frontend и backend запускаются в отдельных окнах PowerShell.

```powershell
# Команды Python выполняются из корня ClinicOS, где расположены pyproject.toml и uv.lock.

# Установить приложение и dev-инструменты (pytest, Ruff) в окружение uv.
uv sync --python 3.14 --extra dev

# Создать корневой локальный .env из безопасного шаблона, не перезаписывая существующие настройки.
if (-not (Test-Path .env)) { Copy-Item .env.example .env }

# Применить миграции к DATABASE_URL из .env.
uv run clinicos db upgrade

# Добавить синтетическую клинику и нормативный акт для демонстрации.
uv run clinicos demo seed

# Создать двух пользователей ClinicOS Demo; команда однократно покажет случайные пароли.
uv run clinicos auth seed-demo-users

# Запустить только backend API на http://127.0.0.1:8000.
just run
```

HTTP API описано через OpenAPI: Swagger UI доступен по `http://127.0.0.1:8000/docs`, схема — `http://127.0.0.1:8000/openapi.json`. `just run` запускает FastAPI через Uvicorn локально; frontend по-прежнему запускается отдельно. Для контейнерного запуска после изменения backend используй `just restart`.

## Запуск backend и PostgreSQL через Docker Compose

Из корня `ClinicOS` выполните:

```powershell
# Собрать backend-образ, запустить PostgreSQL и backend; миграции применяются при запуске контейнера.
docker compose up --build -d

# Добавить демонстрационные данные в PostgreSQL из контейнера backend.
docker compose exec backend clinicos demo seed

# Создать два демо-аккаунта в ClinicOS Demo; сохраните выведенные пароли.
docker compose exec backend clinicos auth seed-demo-users

# Посмотреть журнал backend.
docker compose logs -f backend
```

API будет доступно на `http://127.0.0.1:8000/docs`. Compose использует PostgreSQL с постоянным volume; DOCX и другие артефакты хранятся отдельно в `clinicos_artifacts`. Для локальной демонстрации задан пароль `clinicos-local-only`; перед общим или production-развёртыванием задайте собственный `POSTGRES_PASSWORD` в `.env`. Остановка `docker compose down` сохраняет данные. Frontend остаётся отдельным проектом и запускается по инструкции ниже.

При запуске backend вне Docker база определяется `DATABASE_URL` из корневого `.env`; пример `.env.example` настроен на PostgreSQL по адресу `localhost:5432`.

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

Backend — только API и скачивание файлов, по умолчанию слушает loopback. Он не раздаёт frontend и не формирует HTML. Для PDF-обработки требуются Poppler (`pdftotext`, `pdftoppm`) и Tesseract с языками `rus` и `eng`. Универсальные настройки LLM находятся в корневом `.env`: `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`. По умолчанию используется OpenAI API (`https://api.openai.com/v1`); для другого OpenAI-совместимого провайдера задайте его Base URL и модель. Офлайн-тесты не делают сетевых/платных вызовов.

Сессия не истекает автоматически и завершается выходом из аккаунта. Токен хранится только в памяти браузера, поэтому после перезагрузки страницы нужно войти снова. Для демонстрации команда `clinicos auth seed-demo-users` создаёт два аккаунта в `ClinicOS Demo` и однократно выводит пароли в терминал; уже существующие пароли команда не меняет. Существующие на момент миграции документы принадлежат `ClinicOS Demo`.

Для production разместите `../ClinicOS_frontend/dist` на статическом web-сервере и настройте reverse proxy `/api` на backend. Локальный dev proxy Vite предназначен для разработки и не заменяет production-конфигурацию.

## Демонстрация

1. Выполните `uv run clinicos demo seed` из корня `ClinicOS`: добавятся watchlist постановления № 736 и синтетическая политика без данных пациентов.
2. Откройте frontend на `http://127.0.0.1:5173`. Для проверки источника используйте `POST /api/source-checks` с датами периода.
3. Проверьте извлечение текста, найденные упоминания, статус анализа и цитаты. Ошибка LLM-конфигурации отображается отдельно.
4. После успешного анализа публикации backend автоматически проверит связанные активные документы и создаст предложения только там, где изменение подтверждено. В очереди проверьте источник и фрагменты «было / предлагается / основание».
5. Примите или отклоните предложение. Принятие создаст новую версию DOCX, исходная версия останется в истории. Публикация и анализ могут вызвать оплачиваемые запросы LLM; юридическое решение всегда принимает сотрудник.

Правка DOCX ограничена одним точным непрерывным фрагментом в одном Word `w:t`; сложные документы нужно проверить вручную. Источник и анализ требуют проверки сотрудником, автоматического юридического утверждения нет.

## Команды разработки

Python-команды выполняются из корня `ClinicOS`; frontend-команды — из соседнего `../ClinicOS_frontend/`.

```powershell
# Выполнить unit и offline HTTP E2E тесты на SQLite.
uv run pytest

# Запустить только офлайн E2E со сквозным сценарием документов.
uv run pytest tests/test_offline_e2e.py -vv

# Опционально: один платный запрос анализа PDF № 659 к настроенному LLM-провайдеру.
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
uv run clinicos regulations list

# Повторно обработать публикации с ошибками извлечения/анализа.
uv run clinicos regulations review --retry
```

Подробные команды для миграций, интеграционных проверок и источника приведены в [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) и [`docs/LEGAL_SOURCE_RESEARCH.md`](docs/LEGAL_SOURCE_RESEARCH.md).

## Документация

- [Архитектура](ARCHITECTURE.md)
- [Реализованный функционал и ограничения](docs/IMPLEMENTATION.md)
- [Карта кода](docs/PROJECT_MAP.md)
- [Руководство разработки](docs/DEVELOPMENT.md)
- [Исследование источника публикаций](docs/LEGAL_SOURCE_RESEARCH.md)
