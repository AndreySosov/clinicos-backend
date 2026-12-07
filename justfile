set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

# Показать команды ClinicOS backend.
default:
    just --list

# Запустить FastAPI backend локально на 127.0.0.1:8000.
run:
    uv run clinicos serve

# Пересобрать backend-образ и пересоздать контейнер, чтобы применить изменения кода.
restart:
    docker compose up --build -d backend
