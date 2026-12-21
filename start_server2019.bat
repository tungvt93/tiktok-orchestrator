@echo off
title TikTok Orchestrator - Server 2019
rem Starts beat, worker and web server without Docker. Run setup_server2019.bat once first.
rem PostgreSQL and Redis run as Windows services; settings come from .env.
cd /d "%~dp0"

if not exist "venv\Scripts\activate.bat" (
    echo venv not found. Run setup_server2019.bat first.
    pause
    exit /b 1
)

net start Redis >nul 2>&1

start "Celery Beat" cmd /k "cd /d "%~dp0" && call venv\Scripts\activate.bat && celery -A config.celery beat --loglevel=info"
start "Celery Worker (Watchdog)" cmd /k "cd /d "%~dp0" && watchdog_worker.bat"
start "Django Web Server" cmd /k "cd /d "%~dp0" && call venv\Scripts\activate.bat && python manage.py runserver 0.0.0.0:8000"

echo All services started.
echo Local:  http://127.0.0.1:8000
"C:\Program Files\Tailscale\tailscale.exe" funnel status 2>nul
pause
