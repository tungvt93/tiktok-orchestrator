"""Export YouTube channels that have no topic yet, with their video counts, as CSV."""
import csv
import io

from django.db.models import Count
from django.utils import timezone

from apps.core.models import YouTubeChannel

HEADERS = ["name", "channel_id", "channel_url", "is_active", "video_count", "created_at"]


def export_channels_without_topic_csv() -> bytes:
    """CSV of every channel whose topic is unset, most videos first.

    Encoded as UTF-8 with a BOM so Excel on Windows shows Vietnamese names correctly.
    """
    channels = (
        YouTubeChannel.objects.filter(topic__isnull=True)
        .annotate(video_count=Count("videos"))
        .order_by("-video_count", "name")
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HEADERS)
    for ch in channels:
        writer.writerow([
            ch.name,
            ch.channel_id,
            ch.channel_url,
            ch.is_active,
            ch.video_count,
            timezone.localtime(ch.created_at).strftime("%Y-%m-%d %H:%M"),
        ])
    return buf.getvalue().encode("utf-8-sig")
