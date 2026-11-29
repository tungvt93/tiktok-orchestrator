"""LocalBatch models — tracks batch upload jobs from local folder to TikTok profiles via R2."""
import uuid

from django.db import models


class LocalBatchJob(models.Model):
    """Represents one batch upload session from a local folder."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"          # Created, not yet started
        PROCESSING = "processing", "Processing"  # Actively uploading/distributing
        DONE = "done", "Hoàn thành"
        PARTIAL = "partial", "Một phần thất bại"
        FAILED = "failed", "Thất bại"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=255, help_text="Tên batch, ví dụ: Batch ngày 27/7")
    topic = models.ForeignKey(
        "core.Topic",
        on_delete=models.CASCADE,
        related_name="local_batch_jobs",
    )
    folder_path = models.CharField(max_length=1000, help_text="Đường dẫn folder chứa video trên máy local")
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
        db_table = "local_batch_job"
        ordering = ["-created_at"]
        verbose_name = "Local Batch Job"
        verbose_name_plural = "Local Batch Jobs"

    def __str__(self):
        return f"{self.label} [{self.status}]"

    @property
    def progress_pct(self):
        if self.total_videos == 0:
            return 0
        return round((self.uploaded_count + self.failed_count) / self.total_videos * 100)


class LocalBatchVideo(models.Model):
    """Represents a single video file within a LocalBatchJob."""

    class Status(models.TextChoices):
        PENDING = "pending", "Chờ"
        UPLOADING_R2 = "uploading_r2", "Đang upload R2"
        DISTRIBUTING = "distributing", "Đang phân phối"
        UPLOADED = "uploaded", "Đã upload"
        FAILED = "failed", "Thất bại"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(
        LocalBatchJob,
        on_delete=models.CASCADE,
        related_name="videos",
    )
    original_filename = models.CharField(max_length=500, help_text="Tên file gốc")
    file_path = models.CharField(max_length=1000, help_text="Đường dẫn đầy đủ trên local")
    file_size_bytes = models.BigIntegerField(default=0)
    r2_url = models.URLField(max_length=1000, null=True, blank=True, help_text="URL sau khi upload R2")
    r2_key = models.CharField(max_length=500, null=True, blank=True, help_text="R2 object key để xóa sau")
    assigned_profile = models.ForeignKey(
        "core.TikTokProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="local_batch_videos",
        help_text="Profile được phân công trước khi upload",
    )
    uploaded_to_profile = models.ForeignKey(
        "core.TikTokProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="local_batch_videos_uploaded",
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
        db_table = "local_batch_video"
        ordering = ["created_at"]
        verbose_name = "Local Batch Video"
        verbose_name_plural = "Local Batch Videos"

    def __str__(self):
        return f"{self.original_filename} [{self.status}]"
