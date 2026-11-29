"""Celery task for video distribution to TikTok profiles."""
import logging

from celery import shared_task
from django.utils import timezone

from apps.core.models.video import Video
from apps.core.services.capacity import release_upload_slot
from apps.core.services.distributor import find_best_profile
from apps.core.services.vps_client import upload_to_vps
from apps.core.services.vps_semaphore import acquire, release, acquire_profile_lock, release_profile_lock

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=30, default_retry_delay=30)
def distribute_video(self, video_id, tried_profile_ids=None):
    """
    Distribute a video to the best available TikTok profile.

    Retry strategy:
    - max_retries=30, default_retry_delay=30 (30 seconds)
    - Total retry window: 30 × 30s = 15 minutes
    - Each retry excludes previously failed profile IDs

    Args:
        video_id: UUID string of the Video to distribute.
        tried_profile_ids: List of TikTokProfile UUID strings that have
                           already been tried and failed for this video.
    """
    if tried_profile_ids is None:
        tried_profile_ids = []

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
                if self.request.retries >= self.max_retries:
                    video.status = Video.Status.FAILED
                    video.error_log = "Video/Channel has no topic assigned after max retries"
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
        raise self.retry(kwargs={"tried_profile_ids": tried_profile_ids})

    # Find AND reserve the best matching profile (profile + VPS daily limits checked atomically)
    reservation = find_best_profile(topic, exclude_profile_ids=tried_profile_ids)

    if reservation is None:
        # Reset status to PENDING before retrying
        if self.request.retries >= self.max_retries:
            video.status = Video.Status.FAILED
            video.error_log = (
                f"No available profile after {self.max_retries} retries. "
                f"Tried profile IDs: {tried_profile_ids}"
            )
            video.save(update_fields=["status", "error_log"])
            return

        video.status = Video.Status.PENDING
        video.save(update_fields=["status"])
        raise self.retry(kwargs={"tried_profile_ids": tried_profile_ids})

    profile = reservation.profile

    # Acquire VPS concurrency slot
    vps_id = str(profile.vps.id)
    profile_id = str(profile.id)
    acquired, slot_token = acquire(vps_id, max_slots=profile.vps.max_concurrent_uploads)
    if not acquired:
        release_upload_slot(reservation)
        logger.info("VPS %s at capacity, retrying in 60s for video %s.", vps_id, video.video_id)
        video.status = Video.Status.PENDING
        video.save(update_fields=["status"])
        raise self.retry(kwargs={"tried_profile_ids": tried_profile_ids}, countdown=60)

    # Lock profile to prevent simultaneous uploads on the same profile
    if not acquire_profile_lock(profile_id):
        release(vps_id, slot_token)
        release_upload_slot(reservation)
        logger.info("Profile %s busy, retrying in 30s for video %s.", profile.profile_name, video.video_id)
        video.status = Video.Status.PENDING
        video.save(update_fields=["status"])
        raise self.retry(kwargs={"tried_profile_ids": tried_profile_ids}, countdown=30)

    try:
        success, error = upload_to_vps(
            profile.vps,
            profile.profile_name,
            video.video_url,
        )
    except Exception as exc:
        release(vps_id, slot_token)
        release_profile_lock(profile_id)
        release_upload_slot(reservation)
        raise exc

    if not success:
        release(vps_id, slot_token)
        release_profile_lock(profile_id)
        release_upload_slot(reservation)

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
