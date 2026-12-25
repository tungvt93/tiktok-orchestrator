"""Move topics from YouTube channels with few videos to busier channels that have no topic.

Steps:
  1. Count videos per channel (all time, or only the last --days days).
  2. Donors: channels WITH a topic, fewest videos first (optionally only those with
     at most --max-videos videos).
  3. Receivers: channels WITHOUT a topic, most videos first.
  4. Pair donor[i] with receiver[i] while the receiver has at least --min-gain more
     videos than the donor. The receiver gets the donor's topic; the donor's topic
     becomes NULL.

Usage:
    python manage.py reassign_youtube_topics --dry-run                    # preview only
    python manage.py reassign_youtube_topics --max-videos 5 --min-gain 10
    python manage.py reassign_youtube_topics --days 30 --limit 20
    python manage.py reassign_youtube_topics                              # apply
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.core.models import Video, YouTubeChannel


def _with_video_count(qs, since):
    flt = Q(videos__created_at__gte=since) if since else None
    return qs.annotate(video_total=Count("videos", filter=flt))


class Command(BaseCommand):
    help = (
        "Chuyển topic từ kênh YouTube ít video sang kênh YouTube chưa có topic "
        "nhưng nhiều video hơn."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Chỉ hiển thị kế hoạch chuyển, không ghi vào DB.",
        )
        parser.add_argument(
            "--max-videos",
            type=int,
            default=None,
            help="Chỉ lấy topic từ kênh có tối đa N video (mặc định: không giới hạn).",
        )
        parser.add_argument(
            "--min-gain",
            type=int,
            default=1,
            help="Kênh nhận phải có nhiều hơn kênh cũ ít nhất N video (mặc định: 1).",
        )
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help="Chỉ đếm video vào hệ thống trong N ngày gần nhất (mặc định: toàn bộ).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Chuyển tối đa N topic (mặc định: không giới hạn).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        max_videos = options["max_videos"]
        min_gain = options["min_gain"]
        days = options["days"]
        limit = options["limit"]

        if min_gain < 1:
            raise CommandError("--min-gain phải >= 1.")
        if days is not None and days < 1:
            raise CommandError("--days phải >= 1.")

        since = timezone.now() - timedelta(days=days) if days else None

        donors_qs = _with_video_count(
            YouTubeChannel.objects.filter(topic__isnull=False).select_related("topic"), since
        )
        if max_videos is not None:
            donors_qs = donors_qs.filter(video_total__lte=max_videos)
        donors = list(donors_qs.order_by("video_total", "name"))

        receivers = list(
            _with_video_count(YouTubeChannel.objects.filter(topic__isnull=True), since)
            .order_by("-video_total", "name")
        )

        scope = f"trong {days} ngày gần nhất" if days else "toàn bộ"
        self.stdout.write(
            f"Đếm video: {scope}\n"
            f"Kênh đang có topic (ứng viên nhường topic): {len(donors)}\n"
            f"Kênh chưa có topic (ứng viên nhận topic): {len(receivers)}"
        )

        # Donors ascend and receivers descend, so once a pair misses min_gain all later ones do too
        pairs = []
        for donor, receiver in zip(donors, receivers):
            if receiver.video_total - donor.video_total < min_gain:
                break
            pairs.append((donor, receiver))
            if limit is not None and len(pairs) >= limit:
                break

        if not pairs:
            self.stdout.write(self.style.WARNING("Không có cặp nào đủ điều kiện để chuyển topic."))
            return

        for donor, receiver in pairs:
            self.stdout.write(
                f"  [{donor.topic.name}] {donor.name} ({donor.video_total} video)"
                f" → {receiver.name} ({receiver.channel_id}, {receiver.video_total} video)"
            )

        # Videos still waiting on a donor without their own topic would lose their topic
        pending = Video.objects.filter(
            youtube_channel__in=[d for d, _ in pairs],
            topic__isnull=True,
            status=Video.Status.PENDING,
        ).count()
        if pending:
            self.stdout.write(self.style.WARNING(
                f"{pending} video PENDING của các kênh cũ không có topic riêng: sau khi chuyển "
                "chúng sẽ không còn topic để phân phối."
            ))

        if dry_run:
            self.stdout.write(self.style.NOTICE("Dry-run: chưa ghi gì vào DB."))
            return

        with transaction.atomic():
            for donor, receiver in pairs:
                receiver.topic_id = donor.topic_id
                receiver.save(update_fields=["topic"])
                donor.topic = None
                donor.save(update_fields=["topic"])

        self.stdout.write(self.style.SUCCESS(f"Đã chuyển topic cho {len(pairs)} kênh YouTube."))
