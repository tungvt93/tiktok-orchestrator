"""Celery tasks for YouTube Shorts batch pipeline: Download -> GPU Render -> R2 Upload -> Scheduled Profile Distribution."""
import os
import logging
from pathlib import Path
from celery import shared_task
from django.utils import timezone
from django.conf import settings
from django.db.models import F

from apps.core.models.shorts_batch import ShortsBatchJob, ShortsBatchVideo
from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.services.capacity import release_upload_slot, reserve_upload_slot

logger = logging.getLogger(__name__)


@shared_task
def process_shorts_batch_download_and_render(job_id: str):
    """
    Step 1: Download YouTube Shorts videos using yt-dlp.
    Step 2: Perform GPU side-by-side split rendering matching render_chia_2_gpu.py.
    Step 3: Upload rendered MP4 to Cloudflare R2 bucket.
    Step 4: Delete local MP4 files immediately after successful upload.
    Step 5: Mark videos as READY and job as SCHEDULED for daily distribution.
    """
    try:
        job = ShortsBatchJob.objects.get(id=job_id)
    except ShortsBatchJob.DoesNotExist:
        logger.error("ShortsBatchJob %s not found.", job_id)
        return

    logger.info("Starting download & render pipeline for ShortsBatchJob %s (%s)", job.label, job.channel_url)
    job.status = ShortsBatchJob.Status.DOWNLOADING
    job.started_at = timezone.now()
    job.save(update_fields=["status", "started_at"])

    # 1. Fetch channel videos list
    from apps.core.services.youtube_fetcher import fetch_recent_video_ids
    video_entries = fetch_recent_video_ids(job.channel_url, limit=job.max_videos)

    if not video_entries:
        logger.error("No videos found for channel %s", job.channel_url)
        job.status = ShortsBatchJob.Status.FAILED
        job.notes = "Không tìm thấy video nào trên kênh YouTube."
        job.save(update_fields=["status", "notes"])
        return

    # Truncate to exact max_videos
    video_entries = video_entries[:job.max_videos]
    job.total_videos = len(video_entries)
    job.save(update_fields=["total_videos"])

    download_dir = Path(getattr(settings, "BASE_DIR")) / "downloads" / f"shorts_job_{job.id}"
    download_dir.mkdir(parents=True, exist_ok=True)

    from apps.core.services.downloader import download_video
    from apps.core.services.shorts_renderer import render_shorts_gpu
    from apps.core.services.r2_storage import upload_clip

    for entry in video_entries:
        # Stop processing if job was deleted
        if not ShortsBatchJob.objects.filter(id=job.id).exists():
            logger.info("ShortsBatchJob %s was deleted, terminating download task.", job.id)
            return

        video_id = entry.get("video_id")

        video_url = entry.get("url")
        title = entry.get("title", f"Shorts {video_id}")

        batch_video = ShortsBatchVideo.objects.create(
            batch=job,
            youtube_video_id=video_id,
            title=title,
            youtube_url=video_url,
            status=ShortsBatchVideo.Status.DOWNLOADING,
        )

        try:
            # Download raw video
            raw_filepath, _ = download_video(video_url, output_dir=download_dir)

            # GPU Render
            batch_video.status = ShortsBatchVideo.Status.RENDERING
            batch_video.save(update_fields=["status"])
            job.status = ShortsBatchJob.Status.RENDERING
            job.save(update_fields=["status"])

            rendered_filepath = str(download_dir / f"rendered_{video_id}.mp4")
            render_shorts_gpu(raw_filepath, rendered_filepath)

            # Remove raw downloaded file
            if os.path.exists(raw_filepath):
                try:
                    os.remove(raw_filepath)
                except Exception:
                    pass

            # Upload to R2
            batch_video.status = ShortsBatchVideo.Status.UPLOADING_R2
            batch_video.save(update_fields=["status"])
            job.status = ShortsBatchJob.Status.UPLOADING_R2
            job.save(update_fields=["status"])

            r2_url = upload_clip(rendered_filepath, key_prefix="shorts-batch")
            
            # Derive R2 key
            public_domain = getattr(settings, "R2_PUBLIC_DOMAIN", None)
            if public_domain:
                r2_key = r2_url.replace(public_domain.rstrip("/") + "/", "")
            else:
                r2_key = f"shorts-batch/{os.path.basename(rendered_filepath)}"

            # Immediately delete local rendered file
            if os.path.exists(rendered_filepath):
                try:
                    os.remove(rendered_filepath)
                    logger.info("Deleted local rendered file: %s", rendered_filepath)
                except Exception as e:
                    logger.warning("Failed deleting local rendered file: %s", e)

            # Mark video READY
            batch_video.r2_url = r2_url
            batch_video.r2_key = r2_key
            batch_video.status = ShortsBatchVideo.Status.READY
            try:
                batch_video.save(update_fields=["r2_url", "r2_key", "status"])
            except Exception:
                pass

            logger.info("Successfully processed and uploaded video %s to R2 (%s)", video_id, r2_url)

        except Exception as exc:
            logger.exception("Error processing video %s in batch %s: %s", video_id, job.id, exc)
            try:
                batch_video.status = ShortsBatchVideo.Status.FAILED
                batch_video.error_log = str(exc)
                batch_video.save(update_fields=["status", "error_log"])
            except Exception:
                pass


    # Clean up job download folder if empty
    try:
        if download_dir.exists() and not any(download_dir.iterdir()):
            download_dir.rmdir()
    except Exception:
        pass

    # Update job status
    ready_count = job.videos.filter(status=ShortsBatchVideo.Status.READY).count()
    if ready_count > 0:
        job.status = ShortsBatchJob.Status.SCHEDULED
        job.save(update_fields=["status", "notes"])
        logger.info("Batch %s is ready & SCHEDULED for daily distribution (%d videos ready).", job.label, ready_count)

        # Auto trigger if current local time is past upload_time for today
        now = timezone.localtime(timezone.now())
        if (now.hour > job.upload_time.hour) or (now.hour == job.upload_time.hour and now.minute >= job.upload_time.minute):
            logger.info("Current time %02d:%02d is past upload_time %s. Triggering distribution immediately for job %s.",
                        now.hour, now.minute, job.upload_time, job.id)
            trigger_shorts_batch_distribution(str(job.id))
    else:
        job.status = ShortsBatchJob.Status.FAILED
        job.notes = "Tất cả các video đều xử lý thất bại."
        job.save(update_fields=["status", "notes"])


@shared_task
def check_and_run_daily_shorts_distribution():
    """
    Periodic task (runs every 1 minute via Celery Beat).
    Checks active ShortsBatchJobs whose scheduled upload_time matches current time (HH:MM).
    """
    now = timezone.localtime(timezone.now())
    current_hour = now.hour
    current_minute = now.minute

    logger.debug("Checking daily shorts distribution for time %02d:%02d...", current_hour, current_minute)

    # Find jobs in active status with READY videos
    active_jobs = ShortsBatchJob.objects.filter(
        status__in=[
            ShortsBatchJob.Status.SCHEDULED,
            ShortsBatchJob.Status.PARTIAL,
            ShortsBatchJob.Status.PROCESSING,
        ]
    )

    for job in active_jobs:
        if job.upload_time.hour == current_hour and job.upload_time.minute == current_minute:
            logger.info("Job %s (%s) matches scheduled upload time %02d:%02d. Triggering daily run...",
                        job.label, job.id, current_hour, current_minute)
            trigger_shorts_batch_distribution(str(job.id))



def trigger_shorts_batch_distribution(job_id: str):
    """Trigger today's distribution allocation and queue worker tasks for each profile."""
    try:
        job = ShortsBatchJob.objects.get(id=job_id)
    except ShortsBatchJob.DoesNotExist:
        return

    from apps.core.services.shorts_distributor import plan_daily_shorts_distribution
    plan = plan_daily_shorts_distribution(job)

    if not plan:
        logger.info("No videos or profile capacity available for job %s today.", job.label)
        return

    job.status = ShortsBatchJob.Status.PROCESSING
    job.save(update_fields=["status"])

    for profile_id, video_ids in plan.items():
        distribute_shorts_profile_queue.delay(str(job.id), profile_id, video_ids)


@shared_task(bind=True, max_retries=2)
def distribute_shorts_profile_queue(self, job_id: str, profile_id: str, video_ids: list[str]):
    """
    Process assigned video uploads sequentially for a SINGLE profile without cooldown delays.
    After successful upload to TikTok, immediately deletes the R2 object.
    """
    try:
        job = ShortsBatchJob.objects.get(id=job_id)
        profile = TikTokProfile.objects.select_related("vps").get(id=profile_id)
    except Exception as exc:
        logger.error("Error loading job/profile for distribution queue: %s", exc)
        return

    vps = profile.vps

    from apps.core.services.vps_client import upload_to_vps
    from apps.core.services.vps_semaphore import acquire, release, acquire_profile_lock, release_profile_lock
    from apps.core.services.r2_storage import delete_object

    logger.info("Starting sequential upload queue for profile %s (%d videos)...", profile.profile_name, len(video_ids))

    for video_id in video_ids:
        try:
            video = ShortsBatchVideo.objects.get(id=video_id)
        except ShortsBatchVideo.DoesNotExist:
            continue

        if video.status == ShortsBatchVideo.Status.UPLOADED:
            continue

        # Reserve a daily slot (profile + VPS limits) BEFORE uploading.
        # If the daily limit is reached, stop this queue: the remaining videos stay READY
        # and are picked up by the next day's plan.
        reservation, reason = reserve_upload_slot(profile.id, bypass_cooldown=True)
        if reservation is None:
            logger.info("Daily limit/inactive (%s) for profile %s; leaving remaining videos READY.",
                        reason, profile.profile_name)
            break

        # Lock profile and VPS slot
        if not acquire_profile_lock(str(profile.id)):
            release_upload_slot(reservation)
            logger.info("Profile %s busy, retrying queue in 30s...", profile.profile_name)
            raise self.retry(countdown=30)

        acquired, slot_token = acquire(str(vps.id), max_slots=vps.max_concurrent_uploads)
        if not acquired:
            release_profile_lock(str(profile.id))
            release_upload_slot(reservation)
            logger.info("VPS %s capacity full, retrying queue in 30s...", vps.name)
            raise self.retry(countdown=30)

        video.status = ShortsBatchVideo.Status.DISTRIBUTING
        video.save(update_fields=["status"])

        try:
            # Retry up to 15 times (waiting 30s each = 7.5 minutes) if VPS profile is busy uploading previous video
            max_vps_retries = 15
            success = False
            error = ""

            for attempt in range(max_vps_retries):
                success, error = upload_to_vps(vps, profile.profile_name, video.r2_url)
                if success:
                    break
                if ("already running" in error.lower() or "processing a video" in error.lower()) and attempt < max_vps_retries - 1:
                    logger.info("Profile %s is busy on VPS. Sleeping 30s before retry %d/%d...",
                                profile.profile_name, attempt + 1, max_vps_retries)
                    import time
                    time.sleep(30)
                else:
                    break

        except Exception as exc:
            release(str(vps.id), slot_token)
            release_profile_lock(str(profile.id))
            release_upload_slot(reservation)
            logger.exception("Exception uploading video %s to VPS: %s", video.id, exc)
            video.status = ShortsBatchVideo.Status.FAILED
            video.error_log = str(exc)
            video.save(update_fields=["status", "error_log"])
            ShortsBatchJob.objects.filter(id=job.id).update(failed_count=F("failed_count") + 1)
            continue


        release(str(vps.id), slot_token)
        release_profile_lock(str(profile.id))

        if success:
            # Counters were already set by reserve_upload_slot()

            video.status = ShortsBatchVideo.Status.UPLOADED
            video.uploaded_to_profile = profile
            video.uploaded_at = timezone.now()
            video.save(update_fields=["status", "uploaded_to_profile", "uploaded_at"])

            ShortsBatchJob.objects.filter(id=job.id).update(uploaded_count=F("uploaded_count") + 1)

            # Delete R2 object immediately
            if video.r2_key:
                delete_object(video.r2_key)
                logger.info("Deleted R2 object %s after TikTok upload.", video.r2_key)

        else:
            release_upload_slot(reservation)
            logger.warning("Failed uploading video %s to profile %s: %s", video.title, profile.profile_name, error)
            video.status = ShortsBatchVideo.Status.FAILED
            video.error_log = str(error)
            video.save(update_fields=["status", "error_log"])
            ShortsBatchJob.objects.filter(id=job.id).update(failed_count=F("failed_count") + 1)

    # Check job completion state
    job.refresh_from_db()
    processed = job.uploaded_count + job.failed_count
    if processed >= job.total_videos:
        if job.failed_count == 0:
            job.status = ShortsBatchJob.Status.DONE
        elif job.uploaded_count == 0:
            job.status = ShortsBatchJob.Status.FAILED
        else:
            job.status = ShortsBatchJob.Status.PARTIAL
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "finished_at"])
    elif job.status == ShortsBatchJob.Status.PROCESSING:
        job.status = ShortsBatchJob.Status.SCHEDULED
        job.save(update_fields=["status"])
