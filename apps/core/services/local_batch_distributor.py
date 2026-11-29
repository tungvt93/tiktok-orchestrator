"""Local batch distributor — pre-assigns videos to profiles based on remaining daily capacity."""
import logging

from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.models.local_batch import LocalBatchJob, LocalBatchVideo

logger = logging.getLogger(__name__)

# Statuses that are planned but have NOT yet reserved a slot.
# (DISTRIBUTING and later already hold a reservation, counted in videos_today.)
_UNRESERVED_STATUSES = [LocalBatchVideo.Status.PENDING, LocalBatchVideo.Status.UPLOADING_R2]


def get_profile_capacities(topic, exclude_job=None):
    """
    Return a list of (profile, remaining_slots) tuples for active profiles
    under the given topic, sorted by remaining capacity DESC.

    Remaining = profile daily limit - uploads today - videos already pre-assigned
    to this profile by other batches that have not reserved a slot yet.

    Args:
        topic: Topic model instance.
        exclude_job: LocalBatchJob whose own pending assignments should be ignored
                     (it is being re-planned).

    Returns:
        List of (TikTokProfile, int) tuples with remaining > 0.
    """
    profiles = TikTokProfile.objects.filter(
        topic=topic,
        is_active=True,
        vps__is_active=True,
    ).select_related("vps")

    result = []
    for profile in profiles:
        pending = LocalBatchVideo.objects.filter(
            assigned_profile=profile,
            status__in=_UNRESERVED_STATUSES,
        )
        if exclude_job is not None:
            pending = pending.exclude(batch=exclude_job)
        remaining = profile.remaining_in_window() - pending.count()
        if remaining > 0:
            result.append((profile, remaining))

    # Sort by most remaining capacity first for fair distribution
    result.sort(key=lambda x: x[1], reverse=True)
    return result


def pre_assign_videos(job: LocalBatchJob) -> dict:
    """
    Pre-assign videos in the batch to profiles using round-robin across
    available capacity slots.

    Assignment logic:
    - Build a round-robin list of slots, one per remaining unit of profile capacity.
    - Assign video[i] → slot[i] (round-robin interleaved).
    - Videos exceeding total capacity are left unassigned (assigned_profile=None).

    Note: this is a plan. upload_and_distribute_local_video() reserves a real
    slot before uploading, so a stale plan can never exceed the limits.

    Args:
        job: LocalBatchJob instance with videos prefetched.

    Returns:
        dict with keys:
            assigned: int — number of videos assigned to a profile
            unassigned: int — number of videos with no available profile
            profile_counts: dict — {profile_name: count} breakdown
    """
    topic = job.topic
    capacities = get_profile_capacities(topic, exclude_job=job)

    if not capacities:
        logger.warning("No available profiles for topic %s, all videos left unassigned.", topic.name)
        job.videos.update(assigned_profile=None)
        return {"assigned": 0, "unassigned": job.videos.count(), "profile_counts": {}}

    # Build interleaved slot list: [A, B, C, A, B, C, ...]
    pool = [[profile, remaining] for profile, remaining in capacities]
    slots = []
    while any(item[1] > 0 for item in pool):
        for item in pool:
            if item[1] > 0:
                slots.append(item[0])
                item[1] -= 1

    total_slots = len(slots)
    videos = list(job.videos.filter(status=LocalBatchVideo.Status.PENDING).order_by("created_at"))

    assigned = 0
    unassigned = 0
    profile_counts = {}

    for i, video in enumerate(videos):
        if i < total_slots:
            profile = slots[i]
            video.assigned_profile = profile
            video.save(update_fields=["assigned_profile"])
            profile_counts[profile.profile_name] = profile_counts.get(profile.profile_name, 0) + 1
            assigned += 1
        else:
            # No more slots — leave unassigned
            video.assigned_profile = None
            video.save(update_fields=["assigned_profile"])
            unassigned += 1

    logger.info(
        "Batch %s pre-assignment done: %d assigned, %d unassigned. Profile breakdown: %s",
        job.label, assigned, unassigned, profile_counts,
    )

    return {"assigned": assigned, "unassigned": unassigned, "profile_counts": profile_counts}


def get_capacity_preview(topic_id: str) -> dict:
    """
    Return a capacity summary for a topic to show in the UI before starting.

    Returns:
        dict with:
            total_remaining: int
            profiles: list of {name, vps, remaining, limit, today}
    """
    from apps.core.models.topic import Topic
    try:
        topic = Topic.objects.get(id=topic_id)
    except Topic.DoesNotExist:
        return {"total_remaining": 0, "profiles": []}

    capacities = get_profile_capacities(topic)
    total_remaining = sum(r for _, r in capacities)

    profiles_info = [
        {
            "name": p.profile_name,
            "vps": p.vps.name,
            "remaining": r,
            "limit": p.daily_video_limit,
            "today": p.used_in_window(),
        }
        for p, r in capacities
    ]

    return {"total_remaining": total_remaining, "profiles": profiles_info}
