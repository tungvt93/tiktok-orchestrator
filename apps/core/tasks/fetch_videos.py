"""Celery tasks for automatic/manual YouTube channel fetching and video rendering."""
import logging
import os
from celery import shared_task

from apps.core.models.youtube_channel import YouTubeChannel
from apps.core.models.video import Video
from apps.core.services.capacity import topic_remaining_capacity
from apps.core.services.youtube_fetcher import fetch_recent_video_ids
from apps.core.services.downloader import download_video
from apps.core.services.renderer import render_video_with_outro
from apps.core.services.r2_storage import upload_clip
from apps.core.tasks.distribute import distribute_video

logger = logging.getLogger(__name__)


@shared_task
def fetch_and_process_channel_videos_manual(channel_id: str, max_videos: int, min_views: int, topic_ids: list = None, upload_to_r2: bool = True):
    """
    Manual task to scan videos for a specific YouTube channel with max limit, view count filters, custom topic list, and option to save locally.
    """
    try:
        channel = YouTubeChannel.objects.get(id=channel_id)
    except YouTubeChannel.DoesNotExist:
        logger.error("Channel with ID %s does not exist", channel_id)
        return

    logger.info(
        "Starting manual scan for channel: %s (Max: %d, Min views: %d, Topic IDs: %s, Upload to R2: %s)",
        channel.name, max_videos, min_views, topic_ids, upload_to_r2
    )

    from apps.core.models.topic import Topic
    if topic_ids:
        selected_topics = list(Topic.objects.filter(id__in=topic_ids))
    else:
        selected_topics = [channel.topic] if channel.topic else []

    if not selected_topics:
        logger.warning("No topics selected or assigned to channel %s. Cannot distribute videos.", channel.name)
        return

    # Quét cả tab video dài (/videos) và tab video ngắn (/shorts) của kênh
    target_url_videos = f"https://www.youtube.com/channel/{channel.channel_id}/videos"
    target_url_shorts = f"https://www.youtube.com/channel/{channel.channel_id}/shorts"

    videos_list = fetch_recent_video_ids(target_url_videos, limit=max_videos * 3)
    shorts_list = fetch_recent_video_ids(target_url_shorts, limit=max_videos * 3)

    # Gộp danh sách video, giữ thứ tự và loại bỏ trùng lặp nếu có
    seen_ids = set()
    recent_videos = []
    for item in videos_list + shorts_list:
        if item["video_id"] not in seen_ids:
            seen_ids.add(item["video_id"])
            recent_videos.append(item)

    if not recent_videos:
        logger.info("Không tìm thấy video nào mới từ kênh %s", channel.name)
        return

    for topic in selected_topics:
        # Tính toán dung lượng trống còn lại hôm nay của các profile cùng topic này
        # Sức chứa còn lại: profile + quota VPS, trừ số video đang chờ phân phối
        remaining_capacity = topic_remaining_capacity(topic)

        if remaining_capacity <= 0:
            logger.info("Topic %s đã đạt giới hạn upload hôm nay (0 lượt trống). Bỏ qua quét.", topic.name)
            continue

        actual_limit = min(max_videos, remaining_capacity)
        logger.info("Topic %s: Giới hạn quét thực tế sau khi tính toán sức chứa: %d video", topic.name, actual_limit)

        processed_count = 0
        for item in recent_videos:
            if processed_count >= actual_limit:
                break

            video_id = item["video_id"]
            video_url = item["url"]
            view_count = item["view_count"]

            # 1. Filter by minimum view count
            if view_count < min_views:
                logger.info("Skipping video %s: has %d views (requires %d) for topic %s", video_id, view_count, min_views, topic.name)
                continue

            # Để cho phép upload cùng 1 video lên nhiều topic khác nhau, ta format video_id lưu trong DB kèm ID topic
            db_video_id = f"{video_id}_{topic.id}"

            # 2. Check if already exists in DB
            if Video.objects.filter(video_id=db_video_id).exists():
                continue

            # 3. Create video and queue direct distribution (no download, no render)
            video = Video.objects.create(
                video_id=db_video_id,
                video_url=video_url,
                youtube_channel=channel,
                topic=topic,
                status=Video.Status.PENDING,
                is_split_original=False,
            )
            logger.info("Queued direct distribution for video %s (topic %s, %d views)", video_id, topic.name, view_count)
            distribute_video.delay(str(video.id))
            processed_count += 1


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def render_and_distribute_video(self, video_id: str, upload_to_r2: bool = False):
    """
    Pipeline task: Download, Render (speedup, zoom, outro), and queue distribution.
    (Note: R2 upload temporarily disabled per requirement)
    """
    upload_to_r2 = False  # Tạm thời comment/tắt upload R2, chỉ lưu local và phân phối
    try:
        video = Video.objects.get(id=video_id)
    except Video.DoesNotExist:
        logger.warning("Video %s deleted before rendering could start.", video_id)
        return

    # Update status to processing
    video.status = Video.Status.PROCESSING
    video.save(update_fields=["status"])

    downloaded_path = None
    rendered_path = None

    try:
        # Step 1: Download video from YouTube
        logger.info("Downloading source video for video_id %s...", video.video_id)
        downloaded_path, _ = download_video(video.video_url)

        # Step 2: Render video (Speed + Zoom + Outro)
        logger.info("Rendering video %s...", video.video_id)
        rendered_path = render_video_with_outro(downloaded_path, speed=1.05, zoom=1.05)

        if upload_to_r2:
            # Step 3: Upload rendered video to Cloudflare R2
            logger.info("Uploading rendered video %s to Cloudflare R2...", video.video_id)
            r2_url = upload_clip(rendered_path)

            # Step 4: Update Video record with the R2 URL
            video.video_url = r2_url
            video.status = Video.Status.PENDING  # Reset status so distribute task doesn't skip it
            video.save(update_fields=["video_url", "status"])

            # Step 5: Enqueue final distribution
            logger.info("Queuing distribution task for video %s...", video.video_id)
            distribute_video.delay(str(video.id))
        else:
            # Save rendered video to local downloads folder in project instead of uploading to R2
            import shutil
            from django.conf import settings
            from pathlib import Path
            downloads_dir = Path(settings.BASE_DIR) / "downloads"
            downloads_dir.mkdir(exist_ok=True)

            final_filename = Path(rendered_path).name
            final_path = downloads_dir / final_filename

            shutil.copy2(rendered_path, final_path)
            logger.info("Saved rendered video locally to: %s", final_path)

            from urllib.parse import urljoin
            video.video_url = urljoin(settings.ORCHESTRATOR_URL, f"/downloads/{final_filename}")
            video.status = Video.Status.PENDING
            video.save(update_fields=["video_url", "status"])

            logger.info("Queuing distribution task (local path) for video %s...", video.video_id)
            distribute_video.delay(str(video.id))

    except Exception as e:
        logger.exception("Render task failed for video %s: %s", video.video_id, e)
        video.status = Video.Status.FAILED
        video.error_log = f"Lỗi render: {str(e)}"
        video.save(update_fields=["status", "error_log"])

        # Retry after delay
        if self.request.retries < self.max_retries:
            raise self.retry(exc=e)
    finally:
        # Cleanup temporary local video files
        for path in [downloaded_path, rendered_path]:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                    logger.debug("Cleaned up temp path: %s", path)
                except OSError:
                    pass
