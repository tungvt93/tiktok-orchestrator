"""TikTokProfile model — represents a TikTok profile on a specific VPS."""
import uuid
from datetime import timedelta

from django.db import models
from django.utils import timezone


class TikTokProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    profile_name = models.CharField(max_length=255)
    topic = models.ForeignKey(
        "core.Topic",
        on_delete=models.CASCADE,
        related_name="tiktok_profiles",
    )
    vps = models.ForeignKey(
        "core.VPS",
        on_delete=models.CASCADE,
        related_name="tiktok_profiles",
    )
    daily_video_limit = models.IntegerField(default=5)
    videos_today = models.IntegerField(
        default=0,
        help_text="Số video upload trong cửa sổ 24h hiện tại (tính từ window_started_at).",
    )
    window_started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Mốc bắt đầu cửa sổ 24h: thời điểm upload đầu tiên của cửa sổ. Hết 24h thì reset.",
    )
    last_upload_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    is_beta = models.BooleanField(default=False)
    notes = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "tiktok_profile"
        ordering = ["profile_name"]
        verbose_name = "TikTok Profile"
        verbose_name_plural = "TikTok Profiles"

    WINDOW = timedelta(hours=24)

    def window_active(self, now=None) -> bool:
        """True while the profile's 24h upload window (started by its first upload) is open."""
        if self.window_started_at is None:
            return False
        now = now or timezone.now()
        return now < self.window_started_at + self.WINDOW

    def window_resets_at(self):
        """Time the current window closes (and the counter resets), or None if no window."""
        if self.window_started_at is None:
            return None
        return self.window_started_at + self.WINDOW

    def used_in_window(self, now=None) -> int:
        """Uploads counted in the current 24h window (0 once the window has closed)."""
        return self.videos_today if self.window_active(now) else 0

    def remaining_in_window(self, now=None) -> int:
        return max(0, self.daily_video_limit - self.used_in_window(now))

    def __str__(self):
        return f"{self.profile_name} ({self.vps.name})"
