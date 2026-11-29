"""ShortsBatch models — tracks YouTube Shorts download, GPU render, R2 upload, and scheduled distribution to TikTok profiles."""
import uuid

from django.db import models


class ShortsBatchJob(models.Model):
    """Represents a YouTube Shorts batch download & scheduled distribution campaign."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Nháp"
        DOWNLOADING = "downloading", "Đang tải video"
        RENDERING = "rendering", "Đang render GPU"
        UPLOADING_R2 = "uploading_r2", "Đang upload R2"
        SCHEDULED = "scheduled", "Chờ phân phối hàng ngày"
        PROCESSING = "processing", "Đang phân phối"
        DONE = "done", "Hoàn thành"
        PARTIAL = "partial", "Một phần thất bại"
        FAILED = "failed", "Thất bại"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=255, help_text="Tên campaign / Tên kênh")
    channel_url = models.CharField(max_length=1000, help_text="Link kênh YouTube dạng Shorts")
    max_videos = models.IntegerField(default=10, help_text="Số lượng video muốn tải và xử lý")
    upload_time = models.TimeField(help_text="Khung giờ bắt đầu upload hàng ngày (HH:MM)")
    profiles = models.ManyToManyField(
        "core.TikTokProfile",
        related_name="shorts_batch_jobs",
        help_text="Danh sách profile TikTok được phân phối",
    )
    total_videos = models.IntegerField(default=0)
    uploaded_count = models.IntegerField(default=0)
    failed_count = models.IntegerField(default=0)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    notes = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "shorts_batch_job"
        ordering = ["-created_at"]
        verbose_name = "Shorts Batch Job"
        verbose_name_plural = "Shorts Batch Jobs"

    def __str__(self):
        return f"{self.label} [{self.status}]"

    @property
    def progress_pct(self):
        if self.total_videos == 0:
            return 0
        return round((self.uploaded_count + self.failed_count) / self.total_videos * 100)


class ShortsBatchVideo(models.Model):
    """Represents a single video downloaded from YouTube Shorts inside a ShortsBatchJob."""

    class Status(models.TextChoices):
        PENDING = "pending", "Chờ xử lý"
        DOWNLOADING = "downloading", "Đang tải"
        RENDERING = "rendering", "Đang render"
        UPLOADING_R2 = "uploading_r2", "Đang upload R2"
        READY = "ready", "Đã sẵn sàng trên R2"
        DISTRIBUTING = "distributing", "Đang phân phối"
        UPLOADED = "uploaded", "Đã upload TikTok"
        FAILED = "failed", "Thất bại"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(
        ShortsBatchJob,
        on_delete=models.CASCADE,
        related_name="videos",
    )
    youtube_video_id = models.CharField(max_length=255, help_text="ID video YouTube")
    title = models.CharField(max_length=500, help_text="Tiêu đề video")
    youtube_url = models.CharField(max_length=1000, help_text="Link video gốc")
    r2_url = models.URLField(max_length=1000, null=True, blank=True, help_text="URL file sau khi upload R2")
    r2_key = models.CharField(max_length=500, null=True, blank=True, help_text="R2 object key để xóa sau")
    assigned_profile = models.ForeignKey(
        "core.TikTokProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shorts_batch_videos",
        help_text="Profile phân công upload trong lượt",
    )
    uploaded_to_profile = models.ForeignKey(
        "core.TikTokProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shorts_batch_videos_uploaded",
        help_text="Profile thực tế đã upload thành công",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    error_log = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    uploaded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "shorts_batch_video"
        ordering = ["created_at"]
        verbose_name = "Shorts Batch Video"
        verbose_name_plural = "Shorts Batch Videos"

    def __str__(self):
        return f"{self.title} [{self.status}]"
