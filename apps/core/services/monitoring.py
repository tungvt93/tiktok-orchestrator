"""Health checks for TikTok profiles: which profiles have not uploaded a video recently.

"Last upload" = the newest uploaded_at among all video records that were uploaded
to the profile (distribution, local batch, shorts). A profile with no upload at
all counts as stale.
"""
from datetime import timedelta

from django.db.models import Max, OuterRef, Subquery
from django.db.models.functions import Greatest
from django.utils import timezone

from apps.core.models.local_batch import LocalBatchVideo
from apps.core.models.shorts_batch import ShortsBatchVideo
from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.models.video import Video

STALE_AFTER = timedelta(hours=24)


def _last_upload_of(model):
    return Subquery(
        model.objects.filter(uploaded_to_profile=OuterRef("pk"), uploaded_at__isnull=False)
        .order_by()
        .values("uploaded_to_profile")
        .annotate(last=Max("uploaded_at"))
        .values("last")[:1]
    )


def last_upload_expression():
    """Query expression: newest upload time of a profile (NULL if never uploaded)."""
    return Greatest(
        _last_upload_of(Video),
        _last_upload_of(ShortsBatchVideo),
        _last_upload_of(LocalBatchVideo),
    )


def profiles_with_last_upload():
    """TikTokProfile queryset annotated with `last_upload` (None if never uploaded)."""
    return TikTokProfile.objects.annotate(last_upload=last_upload_expression())


def is_stale(last_upload, now=None) -> bool:
    now = now or timezone.now()
    return last_upload is None or now - last_upload > STALE_AFTER


def stale_profiles(now=None):
    """Active profiles (on active VPS) with no upload in the last 24h, oldest upload first."""
    now = now or timezone.now()
    profiles = (
        profiles_with_last_upload()
        .filter(is_active=True, vps__is_active=True)
        .select_related("vps", "topic")
    )
    stale = [p for p in profiles if is_stale(p.last_upload, now)]
    # Never uploaded first, then the oldest last upload
    return sorted(stale, key=lambda p: (p.last_upload is not None, p.last_upload or now))
