"""Video distribution: a FIFO queue of PENDING videos, dispatched to free upload slots.

Flow:
- distribute_video(video_id): marks the video PENDING and asks for a dispatch.
- dispatch_pending(): walks PENDING videos oldest-first (created_at). For each
  video whose topic has a claimable profile (free VPS slot, profile lock, 24h
  window), it claims the video and starts upload_claimed_video. A topic with no
  claimable profile is skipped for the rest of the pass.
- upload_claimed_video(): uploads, releases the claim, then dispatches again so a
  freed slot is used immediately.
- dispatch_pending also runs on a Celery Beat interval as a safety net.
- A video still waiting after DISTRIBUTE_MAX_WAIT_MINUTES (from created_at) is FAILED.
"""
import logging
import os
from datetime import datetime, timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.models.video import Video
from apps.core.services.capacity import Reservation, release_upload_slot
from apps.core.services.config import get_config
from apps.core.services.distributor import UploadClaim, claim_upload_target
from apps.core.services.vps_client import upload_to_vps
from apps.core.services.vps_semaphore import _get_redis

logger = logging.getLogger(__name__)

DISPATCH_LOCK_KEY = "distribute:dispatch:lock"
DISPATCH_RERUN_KEY = "distribute:dispatch:rerun"
DISPATCH_LOCK_SECONDS = 300


def _max_wait() -> timedelta:
    """How long a video may stay PENDING (measured from created_at) before it is FAILED."""
    default = getattr(settings, "DISTRIBUTE_MAX_WAIT_MINUTES", 1440)
    return timedelta(minutes=int(get_config("distribute_max_wait_minutes", default)))


@shared_task
def distribute_video(video_id):
    """Queue a video for distribution. Processing order is oldest created_at first."""
    Video.objects.filter(id=video_id).exclude(
        status__in=[Video.Status.UPLOADED, Video.Status.PROCESSING]
    ).update(status=Video.Status.PENDING)
    dispatch_pending.delay()


@shared_task
def dispatch_pending():
    """Start uploads for waiting videos, oldest first, while upload slots are free."""
    redis = None
    try:
        redis = _get_redis()
        got_lock = bool(redis.set(DISPATCH_LOCK_KEY, 1, nx=True, ex=DISPATCH_LOCK_SECONDS))
    except Exception as exc:
        # Redis unavailable: run anyway. Claims are still atomic in the database.
        logger.warning("Dispatch lock unavailable, running without it: %s", exc)
        got_lock = True

    if not got_lock:
        # Another pass is running. Ask it to run once more when it finishes,
        # so a video queued during its pass is not left waiting for the beat interval.
        redis.set(DISPATCH_RERUN_KEY, 1, ex=DISPATCH_LOCK_SECONDS)
        return

    try:
        _dispatch_pass()
    finally:
        if redis is not None:
            redis.delete(DISPATCH_LOCK_KEY)
            if redis.delete(DISPATCH_RERUN_KEY):
                dispatch_pending.delay()


def _dispatch_pass():
    now = timezone.now()
    max_wait = _max_wait()
    blocked_topic_ids = set()

    waiting_ids = list(
        Video.objects.filter(status=Video.Status.PENDING)
        .order_by("created_at", "id")
        .values_list("id", flat=True)
    )

    for video_id in waiting_ids:
        video = Video.objects.select_related("topic", "youtube_channel__topic").filter(id=video_id).first()
        if video is None or video.status != Video.Status.PENDING:
            continue

        if now - video.created_at >= max_wait:
            _fail(video, f"No upload slot within {int(max_wait.total_seconds() // 60)} minutes")
            continue

        # Video-specific topic (from manual scan) takes priority over the channel topic
        topic = video.topic or video.youtube_channel.topic
        if topic is None:
            _fail(video, "Video/Channel has no topic assigned")
            continue

        if topic.id in blocked_topic_ids:
            continue

        claim = claim_upload_target(topic)
        if claim is None:
            # No profile of this topic can upload right now; the topic's remaining
            # videos keep waiting, other topics are still tried.
            blocked_topic_ids.add(topic.id)
            continue

        if not _mark_processing(video_id):
            claim.cancel()
            continue

        upload_claimed_video.delay(str(video_id), _serialize_claim(claim))


def _fail(video, reason):
    video.status = Video.Status.FAILED
    video.error_log = reason
    video.save(update_fields=["status", "error_log"])


def _mark_processing(video_id) -> bool:
    with transaction.atomic():
        video = Video.objects.select_for_update().get(id=video_id)
        if video.status != Video.Status.PENDING:
            return False
        video.status = Video.Status.PROCESSING
        video.save(update_fields=["status"])
        return True


@shared_task
def upload_claimed_video(video_id, claim_data):
    """Upload one video using a claim made by dispatch_pending, then dispatch again."""
    claim = _deserialize_claim(claim_data)

    try:
        video = Video.objects.get(id=video_id)
    except Video.DoesNotExist:
        claim.cancel()
        dispatch_pending.delay()
        return

    profile = claim.profile
    success, error = False, ""
    try:
        success, error = upload_to_vps(profile.vps, profile.profile_name, video.video_url)
    except Exception as exc:
        error = f"Unexpected error: {exc}"
    finally:
        # Free the VPS slot and profile lock the moment the upload ends
        if success:
            claim.release_locks()
        else:
            claim.cancel()

    if success:
        # Counters were already set when the claim was made; only mark the video.
        video.status = Video.Status.UPLOADED
        video.uploaded_to_profile = profile
        video.uploaded_at = timezone.now()
        video.save(update_fields=["status", "uploaded_to_profile", "uploaded_at"])
    else:
        video.status = Video.Status.FAILED
        video.error_log = f"[Profile {profile.profile_name}] {error}"
        video.save(update_fields=["status", "error_log"])
        _cleanup_local_file(video)

    dispatch_pending.delay()


def _cleanup_local_file(video):
    """Delete a local temp file after a failed upload (never files in the downloads folder)."""
    try:
        downloads_dir = os.path.abspath(os.path.join(settings.BASE_DIR, "downloads"))
        if not video.video_url or not os.path.exists(video.video_url):
            return
        if os.path.abspath(video.video_url).startswith(downloads_dir):
            return
        os.remove(video.video_url)
        logger.debug("Cleaned up temp video path: %s", video.video_url)
    except OSError:
        pass


def _serialize_claim(claim) -> dict:
    r = claim.reservation
    return {
        "profile_id": str(claim.profile.id),
        "slot_token": claim.slot_token,
        "previous_last_upload_at": r.previous_last_upload_at.isoformat() if r.previous_last_upload_at else None,
        "previous_window_started_at": r.previous_window_started_at.isoformat() if r.previous_window_started_at else None,
    }


def _deserialize_claim(data: dict) -> UploadClaim:
    profile = TikTokProfile.objects.select_related("vps").get(id=data["profile_id"])
    reservation = Reservation(
        profile=profile,
        previous_last_upload_at=_parse_dt(data["previous_last_upload_at"]),
        previous_window_started_at=_parse_dt(data["previous_window_started_at"]),
    )
    return UploadClaim(reservation=reservation, slot_token=data["slot_token"])


def _parse_dt(value):
    return datetime.fromisoformat(value) if value else None
