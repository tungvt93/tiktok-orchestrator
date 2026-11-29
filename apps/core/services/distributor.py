"""Distribution logic — selects the best TikTok profile for a video by topic."""
from django.db.models import F

from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.services.capacity import reserve_upload_slot
from apps.core.services.vps_semaphore import is_profile_busy


def find_best_profile(topic, exclude_profile_ids=None):
    """
    Find and RESERVE the best available TikTok profile for a topic.

    Candidates are ordered by round-robin (least recently used first, then
    fewest uploads today). For each candidate that is not busy in Redis, a
    reservation is attempted: reserve_upload_slot() re-checks the profile
    limit, the VPS daily limit and the cooldown under row locks. The first
    candidate that reserves successfully is returned.

    The caller MUST call release_upload_slot(reservation) if the upload does
    not succeed.

    Args:
        topic: Topic model instance to match profiles against.
        exclude_profile_ids: Optional list of TikTokProfile UUIDs to skip.

    Returns:
        Reservation if a profile was reserved, None otherwise.
    """
    candidates = TikTokProfile.objects.filter(
        topic=topic,
        is_active=True,
        vps__is_active=True,
    ).select_related("vps")

    if exclude_profile_ids:
        candidates = candidates.exclude(id__in=exclude_profile_ids)

    candidates = candidates.order_by(
        F("last_upload_at").asc(nulls_first=True),
        "videos_today",
    )

    bypass_cooldown = getattr(topic, "bypass_cooldown", False)
    for profile in candidates:
        if is_profile_busy(str(profile.id)):
            continue
        reservation, _reason = reserve_upload_slot(profile.id, bypass_cooldown=bypass_cooldown)
        if reservation is not None:
            return reservation

    return None
