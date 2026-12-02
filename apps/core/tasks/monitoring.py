"""Scheduled health checks (morning job)."""
import logging

from celery import shared_task
from django.utils import timezone

from apps.core.models.system_config import SystemConfig
from apps.core.services.monitoring import stale_profiles

logger = logging.getLogger(__name__)

STALE_REPORT_KEY = "stale_profiles_report"


@shared_task
def check_stale_profiles():
    """
    Find active TikTok profiles that have not uploaded a video for more than 24h.

    Logs a warning per profile and stores a text report in SystemConfig
    (key `stale_profiles_report`), which the admin shows in red.
    Returns the number of stale profiles.
    """
    now = timezone.now()
    stale = stale_profiles(now)

    lines = []
    for profile in stale:
        if profile.last_upload is None:
            last = "chưa upload lần nào"
        else:
            last = timezone.localtime(profile.last_upload).strftime("%d/%m/%Y %H:%M")
        line = (
            f"{profile.profile_name} | VPS {profile.vps.name} | topic {profile.topic.name} | "
            f"upload gần nhất: {last}"
        )
        lines.append(line)
        logger.warning("Profile không upload quá 24h: %s", line)

    report = (
        f"Kiểm tra lúc {timezone.localtime(now).strftime('%d/%m/%Y %H:%M')}: "
        + (f"{len(stale)} profile không upload quá 24h\n" + "\n".join(lines) if stale
           else "tất cả profile đều đã upload trong 24h qua")
    )
    SystemConfig.objects.update_or_create(key=STALE_REPORT_KEY, defaults={"value": report})
    logger.info("Stale profile check: %d profile(s) stale.", len(stale))
    return len(stale)
