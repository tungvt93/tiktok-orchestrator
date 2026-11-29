"""Helper logic for distributing YouTube Shorts batch videos to selected TikTok profiles."""
import logging
from typing import Dict, List

from apps.core.models.shorts_batch import ShortsBatchJob, ShortsBatchVideo

logger = logging.getLogger(__name__)


def plan_daily_shorts_distribution(job: ShortsBatchJob) -> Dict[str, List[str]]:
    """
    Plan the allocation of READY videos for today's scheduled run.

    Each profile gets at most its remaining daily capacity. The plan is only an
    estimate: distribute_shorts_profile_queue() reserves a slot before every upload.

    Args:
        job: ShortsBatchJob instance.

    Returns:
        Dict mapping profile_id (str) -> list of video_id (str) to upload.
    """
    profiles = list(
        job.profiles.filter(is_active=True, vps__is_active=True).select_related("vps")
    )
    if not profiles:
        logger.warning("ShortsBatchJob %s has no active profiles with active VPS.", job.id)
        return {}

    ready_videos = list(job.videos.filter(status=ShortsBatchVideo.Status.READY).order_by("created_at"))
    if not ready_videos:
        logger.info("ShortsBatchJob %s has no READY videos to distribute today.", job.id)
        return {}

    plan: Dict[str, List[str]] = {}
    video_idx = 0

    for profile in profiles:
        capacity = min(profile.remaining_in_window(), len(ready_videos) - video_idx)
        if capacity <= 0:
            logger.info("Profile %s has no remaining daily capacity, skipping.", profile.profile_name)
            continue

        assigned_for_profile = []
        for v in ready_videos[video_idx:video_idx + capacity]:
            v.assigned_profile = profile
            v.save(update_fields=["assigned_profile"])
            assigned_for_profile.append(str(v.id))
        video_idx += len(assigned_for_profile)

        if assigned_for_profile:
            plan[str(profile.id)] = assigned_for_profile

        if video_idx >= len(ready_videos):
            break

    logger.info("Distribution plan for ShortsBatchJob %s: %d profiles scheduled, %d videos allocated.",
                job.label, len(plan), video_idx)
    return plan
