"""Celery application config for TikTok Video Orchestrator."""
import os

from celery import Celery
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("tiktok_orchestrator")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

app.conf.imports = (
    "apps.core.tasks.distribute",
    "apps.core.tasks.reset",
    "apps.core.tasks.split",
    "apps.core.tasks.fetch_videos",
    "apps.core.tasks.local_batch",
    "apps.core.tasks.shorts_batch",
    "apps.core.tasks.monitoring",
)

# Periodic tasks (Celery Beat)
app.conf.beat_schedule = {
    "reset-daily-video-counters": {
        "task": "apps.core.tasks.reset.reset_daily_video_counters",
        "schedule": crontab(minute=0),  # hourly: close expired 24h upload windows
    },
    "reset-gemini-usage-counters": {
        "task": "apps.core.tasks.reset.reset_gemini_usage_counters",
        "schedule": crontab(hour=0, minute=3),
    },
    "cleanup-r2-daily": {
        "task": "apps.core.tasks.reset.cleanup_r2_daily",
        "schedule": crontab(hour=0, minute=6),
    },
    "check-stale-profiles-morning": {
        "task": "apps.core.tasks.monitoring.check_stale_profiles",
        # 01:00 UTC = 08:00 Vietnam time (UTC+7); CELERY_TIMEZONE is UTC
        "schedule": crontab(hour=1, minute=0),
    },
    "dispatch-pending-videos": {
        "task": "apps.core.tasks.distribute.dispatch_pending",
        "schedule": 30.0,  # safety net: start waiting videos even if no upload just finished
    },
    "check-daily-shorts-distribution": {
        "task": "apps.core.tasks.shorts_batch.check_and_run_daily_shorts_distribution",
        "schedule": crontab(minute="*"),  # Run every minute to match scheduled upload_time
    },
}

