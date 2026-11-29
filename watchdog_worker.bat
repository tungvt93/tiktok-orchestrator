@echo off
title TikTok Orchestrator - Celery Watchdog
echo ==================================================
echo Celery Worker Watchdog - Auto-restart on hang
echo ==================================================

set DB_HOST=127.0.0.1
set DB_PORT=5433
set REDIS_URL=redis://127.0.0.1:6379/0
set CELERY_BROKER_URL=redis://127.0.0.1:6379/1
set CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/2

:loop
echo [%TIME%] Starting Celery Worker...
.\venv\Scripts\celery.exe -A config.celery worker --loglevel=info --pool=threads --concurrency=5 --heartbeat-interval=10 --max-tasks-per-child=50

echo [%TIME%] Worker stopped or crashed! Restarting in 5 seconds...
timeout /t 5 /nobreak ^> nul
goto loop
