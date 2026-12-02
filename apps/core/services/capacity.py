"""Upload capacity per TikTok profile: rolling 24h window, enforced atomically.

Each profile has a window that starts at its first upload (window_started_at).
Within the window, at most daily_video_limit uploads are allowed (videos_today).
When the window closes (24h after window_started_at) the counter is reset and
the next upload opens a new window.

Concurrency per VPS (how many profiles upload at the same time) is NOT handled
here; it is enforced by the Redis semaphore in vps_semaphore.acquire() using
VPS.max_concurrent_uploads.

Uploads must call reserve_upload_slot() BEFORE uploading and
release_upload_slot() if the upload does not succeed.
"""
import logging
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from apps.core.models.tiktok_profile import TikTokProfile

logger = logging.getLogger(__name__)

REASON_OK = "ok"
REASON_INACTIVE = "inactive"
REASON_PROFILE_LIMIT = "profile_limit"


@dataclass
class Reservation:
    profile: TikTokProfile
    previous_last_upload_at: datetime | None
    previous_window_started_at: datetime | None


def reserve_upload_slot(profile_id):
    """Atomically check and reserve one upload slot in the profile's 24h window.

    Locks the profile row, so concurrent reservations for the same profile are
    serialized. If no window is open, this upload opens one (its time is the
    window start). There is no cooldown between uploads.
    Returns (Reservation | None, reason).
    """
    now = timezone.now()

    with transaction.atomic():
        profile = TikTokProfile.objects.select_for_update().select_related("vps").get(id=profile_id)

        if not profile.is_active or not profile.vps.is_active:
            return None, REASON_INACTIVE

        if not profile.window_active(now):
            # Window closed or never opened: counter starts from zero
            profile.videos_today = 0
            profile.window_started_at = None

        if profile.videos_today >= profile.daily_video_limit:
            return None, REASON_PROFILE_LIMIT

        previous_last = profile.last_upload_at
        previous_window = profile.window_started_at
        if profile.window_started_at is None:
            profile.window_started_at = now
        profile.videos_today += 1
        profile.last_upload_at = now
        profile.save(update_fields=["videos_today", "window_started_at", "last_upload_at"])

    return (
        Reservation(profile=profile, previous_last_upload_at=previous_last,
                    previous_window_started_at=previous_window),
        REASON_OK,
    )


def release_upload_slot(reservation) -> None:
    """Undo a reservation after an upload that did not succeed."""
    if reservation is None:
        return
    with transaction.atomic():
        profile = TikTokProfile.objects.select_for_update().get(id=reservation.profile.id)
        if profile.videos_today > 0:
            profile.videos_today -= 1
        profile.last_upload_at = reservation.previous_last_upload_at
        if profile.videos_today == 0:
            # No uploads left in this window: restore the window state from before the reservation
            profile.window_started_at = reservation.previous_window_started_at
        profile.save(update_fields=["videos_today", "window_started_at", "last_upload_at"])


def expire_closed_windows(now=None) -> int:
    """Reset counters of profiles whose 24h window has closed. Returns number of profiles reset."""
    now = now or timezone.now()
    closed = TikTokProfile.objects.filter(window_started_at__lte=now - TikTokProfile.WINDOW)
    return closed.update(videos_today=0, window_started_at=None)


def topic_remaining_capacity(topic) -> int:
    """Slots still free for a topic in the current windows, minus videos already waiting to be distributed."""
    from apps.core.models.video import Video

    now = timezone.now()
    profiles = TikTokProfile.objects.filter(topic=topic, is_active=True, vps__is_active=True)
    total = sum(p.remaining_in_window(now) for p in profiles)
    pending = Video.objects.filter(topic=topic, status=Video.Status.PENDING).count()
    return max(0, total - pending)
