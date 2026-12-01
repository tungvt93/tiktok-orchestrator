"""Celery task for video distribution to TikTok profiles."""
import logging

from celery import shared_task
from django.utils import timezone

from apps.core.models.video import Video
from apps.core.services.config import get_config
from apps.core.services.distributor import claim_upload_target
from apps.core.services.vps_client import upload_to_vps

logger = logging.getLogger(__name__)

# How often a waiting video checks for a free upload slot.
WAIT_POLL_SECONDS = 10
# How long a video without a topic waits between checks.
TOPIC_POLL_SECONDS = 30


def _max_wait_seconds() -> int:
    """Longest a video may wait for a slot before it is marked FAILED."""
    from django.conf import settings

    default = getattr(settings, "DISTRIBUTE_MAX_WAIT_MINUTES", 180)
    return int(get_config("distribute_max_wait_minutes", default)) * 60


@shared_task(bind=True, max_retries=None)
def distribute_video(self, video_id, tried_profile_ids=None, wait_started_at=None):
    """
    Distribute a video to a TikTok profile that can upload right now.

    Waiting strategy:
    - If no profile can upload now (VPS slots full, cooldown, limits), the task
      re-checks every WAIT_POLL_SECONDS, so the video starts within seconds of
      a slot being freed.
    - Waiting is bounded by time, not by a retry count: after
      DISTRIBUTE_MAX_WAIT_MINUTES the video is marked FAILED.

    Args:
        video_id: UUID string of the Video to distribute.
        tried_profile_ids: List of TikTokProfile UUID strings that have
                           already been tried and failed for this video.
        wait_started_at: Unix timestamp of the first attempt (set automatically).
    """
    if tried_profile_ids is None:
        tried_profile_ids = []
    if wait_started_at is None:
        wait_started_at = timezone.now().timestamp()
    waited = timezone.now().timestamp() - wait_started_at
    retry_kwargs = {"tried_profile_ids": tried_profile_ids, "wait_started_at": wait_started_at}

    from django.db import transaction

    try:
        with transaction.atomic():
            video = Video.objects.select_for_update().get(id=video_id)
            if video.status in [Video.Status.UPLOADED, Video.Status.PROCESSING]:
                logger.info("Video %s is already %s, skipping duplicate distribution.", video.video_id, video.status)
                return

            channel = video.youtube_channel
            # Prioritize video-specific topic (from manual scan) over channel default topic
            topic = video.topic or channel.topic
            if topic is None:
                if waited >= _max_wait_seconds():
                    video.status = Video.Status.FAILED
                    video.error_log = "Video/Channel has no topic assigned after max wait time"
                    video.save(update_fields=["status", "error_log"])
                    return
                # We will raise retry outside the transaction or roll back
                # Let's handle retry outside the atomic block
                raise_retry_topic = True
            else:
                raise_retry_topic = False

            if not raise_retry_topic:
                # Claim the video immediately
                video.status = Video.Status.PROCESSING
                video.save(update_fields=["status"])
    except Video.DoesNotExist:
        # Video was deleted — nothing to do
        return

    if raise_retry_topic:
        raise self.retry(kwargs=retry_kwargs, countdown=TOPIC_POLL_SECONDS)

    # Claim a profile that can upload right now: free VPS slot + profile lock +
    # 24h-window reservation. Profiles on a full VPS are skipped.
    claim = claim_upload_target(topic, exclude_profile_ids=tried_profile_ids)

    if claim is None:
        # Nothing can upload right now (every VPS full, or profiles on cooldown /
        # at their limit). Poll again shortly so the video starts as soon as a
        # slot frees up.
        if waited >= _max_wait_seconds():
            video.status = Video.Status.FAILED
            video.error_log = (
                f"No upload slot became available within {int(waited // 60)} minutes. "
                f"Tried profile IDs: {tried_profile_ids}"
            )
            video.save(update_fields=["status", "error_log"])
            return

        video.status = Video.Status.PENDING
        video.save(update_fields=["status"])
        raise self.retry(kwargs=retry_kwargs, countdown=WAIT_POLL_SECONDS)

    profile = claim.profile

    success, error = False, ""
    try:
        success, error = upload_to_vps(
            profile.vps,
            profile.profile_name,
            video.video_url,
        )
    finally:
        # Free the VPS slot the moment the upload ends so the next waiting video can start.
        if success:
            claim.release_locks()
        else:
            claim.cancel()

    if success:
        # Counters were already incremented by reserve_upload_slot(); only mark the video.
        # Mark video as uploaded
        video.status = Video.Status.UPLOADED
        video.uploaded_to_profile = profile
        video.uploaded_at = timezone.now()
        video.save(update_fields=["status", "uploaded_to_profile", "uploaded_at"])
    else:
        # Track the failed profile
        tried_profile_ids.append(str(profile.id))
        video.retry_count = self.request.retries + 1
        video.error_log = f"[Profile {profile.profile_name}] {error}"
        
        # Mark as FAILED immediately without retrying
        video.status = Video.Status.FAILED
        video.save(update_fields=["retry_count", "error_log", "status"])

        # Clean up local video file (only if it is not in the project's 'downloads' folder)
        import os
        from django.conf import settings
        try:
            downloads_dir = os.path.join(settings.BASE_DIR, "downloads")
            is_in_downloads = False
            if video.video_url:
                is_in_downloads = os.path.abspath(video.video_url).startswith(os.path.abspath(downloads_dir))
            
            if video.video_url and os.path.exists(video.video_url) and not is_in_downloads:
                os.remove(video.video_url)
                logger.debug("Cleaned up temp video path: %s", video.video_url)
        except OSError:
            pass
        
        # Enqueue next pending video
        next_video = Video.objects.filter(status=Video.Status.PENDING).exclude(id=video.id).order_by("created_at").first()
        if next_video:
            distribute_video.delay(str(next_video.id))
        
        return
