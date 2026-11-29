"""Celery tasks for local batch video upload: R2 upload + VPS distribution."""
import logging
import os

from celery import shared_task
from django.utils import timezone

from apps.core.models.local_batch import LocalBatchJob, LocalBatchVideo
from apps.core.services.capacity import (
    REASON_COOLDOWN,
    REASON_INACTIVE,
    REASON_PROFILE_LIMIT,
    release_upload_slot,
    reserve_upload_slot,
)

logger = logging.getLogger(__name__)

_RESERVE_FAILURE_MESSAGES = {
    REASON_PROFILE_LIMIT: "Profile đã đạt giới hạn video/ngày",
    REASON_INACTIVE: "Profile hoặc VPS đang tắt",
}


@shared_task
def start_local_batch(job_id: str):
    """
    Entry point: pre-assign videos to profiles, then queue individual upload tasks.

    Args:
        job_id: UUID string of the LocalBatchJob to process.
    """
    try:
        job = LocalBatchJob.objects.get(id=job_id)
    except LocalBatchJob.DoesNotExist:
        logger.error("LocalBatchJob %s not found.", job_id)
        return

    job.status = LocalBatchJob.Status.PROCESSING
    job.started_at = timezone.now()
    job.save(update_fields=["status", "started_at"])

    # Pre-assign videos to profiles based on remaining capacity
    from apps.core.services.local_batch_distributor import pre_assign_videos
    result = pre_assign_videos(job)

    logger.info(
        "Batch %s: %d assigned, %d unassigned. Queuing upload tasks...",
        job.label, result["assigned"], result["unassigned"]
    )

    # Queue one upload task per video
    videos = job.videos.filter(status=LocalBatchVideo.Status.PENDING)
    for video in videos:
        upload_and_distribute_local_video.delay(str(video.id))


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def upload_and_distribute_local_video(self, local_video_id: str):
    """
    For a single LocalBatchVideo:
    1. Upload file from local disk to Cloudflare R2 (prefix: local-batch/)
    2. Call VPS API to upload to TikTok using the assigned profile
    3. On success: delete R2 object, update counters
    4. On failure: record error, update batch failed_count

    Args:
        local_video_id: UUID string of the LocalBatchVideo to process.
    """
    try:
        local_video = LocalBatchVideo.objects.select_related(
            "batch", "batch__topic", "assigned_profile", "assigned_profile__vps"
        ).get(id=local_video_id)
    except LocalBatchVideo.DoesNotExist:
        logger.warning("LocalBatchVideo %s not found, skipping.", local_video_id)
        return

    job = local_video.batch

    # Skip if no profile was assigned (no capacity)
    if local_video.assigned_profile is None:
        local_video.status = LocalBatchVideo.Status.FAILED
        local_video.error_log = "Không có profile khả dụng để phân công (đã hết slot hôm nay)"
        local_video.save(update_fields=["status", "error_log"])
        _update_job_counters(job, failed=True)
        return

    # Verify file still exists on disk
    if not os.path.exists(local_video.file_path):
        local_video.status = LocalBatchVideo.Status.FAILED
        local_video.error_log = f"File không tồn tại trên disk: {local_video.file_path}"
        local_video.save(update_fields=["status", "error_log"])
        _update_job_counters(job, failed=True)
        return

    profile = local_video.assigned_profile
    vps = profile.vps
    bypass_cooldown = getattr(job.topic, "bypass_cooldown", False)

    # ── Step 0: Reserve a slot BEFORE any upload work ────────────────────
    # Checks profile daily limit, VPS daily limit and cooldown atomically.
    reservation, reason = reserve_upload_slot(profile.id, bypass_cooldown=bypass_cooldown)
    if reservation is None:
        if reason == REASON_COOLDOWN:
            logger.info("Profile %s on cooldown, retrying in 60s for local_video %s.", profile.profile_name, local_video_id)
            local_video.status = LocalBatchVideo.Status.PENDING
            local_video.save(update_fields=["status"])
            raise self.retry(countdown=60, max_retries=20)
        local_video.status = LocalBatchVideo.Status.FAILED
        local_video.error_log = _RESERVE_FAILURE_MESSAGES.get(reason, f"Không thể phân bổ slot ({reason})")
        local_video.save(update_fields=["status", "error_log"])
        _update_job_counters(job, failed=True)
        return

    # ── Step 1: Upload to R2 ─────────────────────────────────────────────
    local_video.status = LocalBatchVideo.Status.UPLOADING_R2
    local_video.save(update_fields=["status"])

    try:
        from apps.core.services.r2_storage import upload_clip
        r2_url = upload_clip(local_video.file_path, key_prefix="local-batch")

        # Extract key from URL for later deletion
        from django.conf import settings
        public_domain = getattr(settings, "R2_PUBLIC_DOMAIN", None)
        if public_domain:
            # URL format: https://domain/local-batch/filename.mp4
            r2_key = r2_url.replace(public_domain.rstrip("/") + "/", "")
        else:
            # Presigned URL — derive key from filename
            bucket = getattr(settings, "R2_BUCKET_NAME", "tiktok-clips")
            r2_key = f"local-batch/{os.path.basename(local_video.file_path)}"

        local_video.r2_url = r2_url
        local_video.r2_key = r2_key
        local_video.save(update_fields=["r2_url", "r2_key"])

    except Exception as exc:
        release_upload_slot(reservation)
        logger.exception("R2 upload failed for local_video %s: %s", local_video_id, exc)
        if self.request.retries < self.max_retries:
            local_video.status = LocalBatchVideo.Status.PENDING
            local_video.save(update_fields=["status"])
            raise self.retry(exc=exc)
        local_video.status = LocalBatchVideo.Status.FAILED
        local_video.error_log = f"R2 upload thất bại: {exc}"
        local_video.save(update_fields=["status", "error_log"])
        _update_job_counters(job, failed=True)
        return

    # ── Step 2: Upload to VPS via assigned profile ───────────────────────
    from apps.core.services.vps_semaphore import (
        acquire, release,
        acquire_profile_lock, release_profile_lock
    )

    # Check 1: Profile lock (ensure no simultaneous upload on the same profile)
    if not acquire_profile_lock(str(profile.id)):
        release_upload_slot(reservation)
        logger.info("Profile %s is currently busy with another upload, retrying in 60s for local_video %s.", profile.profile_name, local_video_id)
        local_video.status = LocalBatchVideo.Status.PENDING
        local_video.save(update_fields=["status"])
        raise self.retry(countdown=60)

    # Check 2: Acquire VPS concurrency semaphore (max 3 concurrent per VPS)
    acquired, slot_token = acquire(str(vps.id), max_slots=vps.max_concurrent_uploads)
    if not acquired:
        release_profile_lock(str(profile.id))
        release_upload_slot(reservation)
        logger.info("VPS %s at capacity (max concurrent slots reached), retrying in 60s for local_video %s.", vps.name, local_video_id)
        local_video.status = LocalBatchVideo.Status.PENDING
        local_video.save(update_fields=["status"])
        raise self.retry(countdown=60)

    local_video.status = LocalBatchVideo.Status.DISTRIBUTING
    local_video.save(update_fields=["status"])

    try:
        from apps.core.services.vps_client import upload_to_vps
        success, error = upload_to_vps(vps, profile.profile_name, local_video.r2_url)
    except Exception as exc:
        release(str(vps.id), slot_token)
        release_profile_lock(str(profile.id))
        release_upload_slot(reservation)
        raise exc

    if success:
        release(str(vps.id), slot_token)
        release_profile_lock(str(profile.id))

        # Counters (videos_today, last_upload_at) were set by reserve_upload_slot().

        # Mark video uploaded
        local_video.status = LocalBatchVideo.Status.UPLOADED
        local_video.uploaded_to_profile = profile
        local_video.uploaded_at = timezone.now()
        local_video.save(update_fields=["status", "uploaded_to_profile", "uploaded_at"])

        # Clean up R2 object immediately
        if local_video.r2_key:
            from apps.core.services.r2_storage import delete_object
            delete_object(local_video.r2_key)

        _update_job_counters(job, failed=False)
        logger.info(
            "✅ local_video %s uploaded to %s on %s",
            local_video.original_filename, profile.profile_name, vps.name
        )

    else:
        release(str(vps.id), slot_token)
        release_profile_lock(str(profile.id))
        release_upload_slot(reservation)

        logger.warning("VPS upload failed for local_video %s: %s", local_video_id, error)

        # Retry with backoff if retries remain
        if self.request.retries < self.max_retries:
            local_video.status = LocalBatchVideo.Status.PENDING
            local_video.save(update_fields=["status"])
            raise self.retry(countdown=60 * (self.request.retries + 1))

        local_video.status = LocalBatchVideo.Status.FAILED
        local_video.error_log = f"VPS upload thất bại: {error}"
        local_video.save(update_fields=["status", "error_log"])
        _update_job_counters(job, failed=True)


def _update_job_counters(job: LocalBatchJob, failed: bool):
    """Atomically increment uploaded_count or failed_count, then update job status."""
    from django.db.models import F
    if failed:
        LocalBatchJob.objects.filter(id=job.id).update(failed_count=F("failed_count") + 1)
    else:
        LocalBatchJob.objects.filter(id=job.id).update(uploaded_count=F("uploaded_count") + 1)

    # Refresh and check completion
    job.refresh_from_db()
    processed = job.uploaded_count + job.failed_count

    if processed >= job.total_videos:
        if job.failed_count == 0:
            job.status = LocalBatchJob.Status.DONE
        elif job.uploaded_count == 0:
            job.status = LocalBatchJob.Status.FAILED
        else:
            job.status = LocalBatchJob.Status.PARTIAL
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "finished_at"])
        logger.info(
            "Batch %s finished: %d uploaded, %d failed.",
            job.label, job.uploaded_count, job.failed_count
        )
