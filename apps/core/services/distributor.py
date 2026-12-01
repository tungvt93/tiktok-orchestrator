"""Distribution logic — selects a TikTok profile that can upload a video right now."""
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.services.capacity import (
    Reservation,
    _cooldown_minutes,
    release_upload_slot,
    reserve_upload_slot,
)
from apps.core.services.vps_semaphore import (
    acquire,
    acquire_profile_lock,
    has_free_slot,
    is_profile_busy,
    release,
    release_profile_lock,
)


@dataclass
class UploadClaim:
    """Everything an upload holds: the 24h-window reservation, a VPS slot and the profile lock."""

    reservation: Reservation
    slot_token: str | None

    @property
    def profile(self) -> TikTokProfile:
        return self.reservation.profile

    def release_locks(self) -> None:
        """Free the VPS slot and the profile lock. Call as soon as the upload ends."""
        release(str(self.profile.vps_id), self.slot_token)
        release_profile_lock(str(self.profile.id))

    def cancel(self) -> None:
        """Free the locks and give the reserved upload back (upload did not succeed)."""
        self.release_locks()
        release_upload_slot(self.reservation)


def claim_upload_target(topic, exclude_profile_ids=None):
    """
    Find a profile of the topic that can start uploading NOW and claim it.

    Candidates are ordered round-robin (least recently used first, then fewest
    uploads in the window). A candidate is taken only if all of these succeed:
    its VPS has a free concurrency slot, the profile is not already uploading,
    and reserve_upload_slot() accepts it (24h limit + cooldown, under a row
    lock). Profiles on a VPS that is full are skipped so that a free slot on
    any other VPS is used immediately.

    The caller MUST call claim.release_locks() when the upload ends, or
    claim.cancel() if it did not succeed.

    Returns:
        UploadClaim, or None if nothing can upload right now.
    """
    now = timezone.now()
    bypass_cooldown = getattr(topic, "bypass_cooldown", False)

    candidates = TikTokProfile.objects.filter(
        topic=topic,
        is_active=True,
        vps__is_active=True,
    ).select_related("vps")

    if exclude_profile_ids:
        candidates = candidates.exclude(id__in=exclude_profile_ids)

    if not bypass_cooldown:
        # Pre-filter only; reserve_upload_slot() re-checks under the row lock.
        cutoff = now - timedelta(minutes=_cooldown_minutes())
        candidates = candidates.filter(Q(last_upload_at__isnull=True) | Q(last_upload_at__lte=cutoff))

    candidates = candidates.order_by(
        F("last_upload_at").asc(nulls_first=True),
        "videos_today",
    )

    full_vps_ids = set()
    for profile in candidates:
        vps_id = str(profile.vps_id)
        profile_id = str(profile.id)
        max_slots = profile.vps.max_concurrent_uploads

        if vps_id in full_vps_ids:
            continue
        if profile.remaining_in_window(now) <= 0:
            continue
        if is_profile_busy(profile_id):
            continue
        if not has_free_slot(vps_id, max_slots):
            full_vps_ids.add(vps_id)
            continue

        reservation, _reason = reserve_upload_slot(profile.id, bypass_cooldown=bypass_cooldown)
        if reservation is None:
            continue

        acquired, slot_token = acquire(vps_id, max_slots=max_slots)
        if not acquired:
            release_upload_slot(reservation)
            full_vps_ids.add(vps_id)
            continue

        if not acquire_profile_lock(profile_id):
            release(vps_id, slot_token)
            release_upload_slot(reservation)
            continue

        return UploadClaim(reservation=reservation, slot_token=slot_token)

    return None
