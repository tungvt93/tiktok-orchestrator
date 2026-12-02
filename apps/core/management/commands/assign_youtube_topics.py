"""Assign TikTok groups (Topics) to YouTube channels that have no group yet.

Steps:
  1. Take YouTube channels with topic = NULL, most videos first (then by name).
  2. Take TikTok profiles whose topic is not used by ANY YouTube channel,
     and collect their distinct topics (ordered by name).
  3. Pair them one-to-one: channel[i] gets topic[i]. Stops when either list runs out.

Usage:
    python manage.py assign_youtube_topics --dry-run   # preview only
    python manage.py assign_youtube_topics             # apply
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count

from apps.core.models import TikTokProfile, Topic, YouTubeChannel


class Command(BaseCommand):
    help = "Gán group (Topic) từ profile TikTok chưa dùng cho các kênh YouTube chưa có group."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Chỉ hiển thị kế hoạch gán, không ghi vào DB.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]

        # Channels without a topic, the ones with the most videos first (tie-break by name)
        channels = list(
            YouTubeChannel.objects.filter(topic__isnull=True)
            .annotate(video_total=Count("videos"))
            .order_by("-video_total", "name")
        )

        used_topic_ids = set(
            YouTubeChannel.objects.filter(topic__isnull=False).values_list("topic_id", flat=True)
        )
        unused_profiles = TikTokProfile.objects.exclude(topic_id__in=used_topic_ids).select_related("topic")

        topics_by_id: dict = {}
        for profile in unused_profiles:
            topics_by_id.setdefault(profile.topic_id, profile.topic)
        topics = sorted(topics_by_id.values(), key=lambda t: t.name.casefold())

        self.stdout.write(
            f"YouTube channel chưa có group: {len(channels)}\n"
            f"Group chưa gán cho kênh YouTube nào (từ profile TikTok): {len(topics)}"
        )

        pairs = list(zip(channels, topics))
        if not pairs:
            self.stdout.write(self.style.WARNING("Không có cặp nào để gán."))
            return

        for channel, topic in pairs:
            self.stdout.write(
                f"  {channel.name} ({channel.channel_id}, {channel.video_total} video) → {topic.name}"
            )

        leftover_channels = channels[len(pairs):]
        leftover_topics = topics[len(pairs):]
        if leftover_channels:
            self.stdout.write(self.style.WARNING(
                f"{len(leftover_channels)} kênh YouTube sẽ chưa có group (hết group để gán)."
            ))
        if leftover_topics:
            self.stdout.write(self.style.WARNING(
                f"{len(leftover_topics)} group còn thừa (hết kênh YouTube để gán): "
                + ", ".join(t.name for t in leftover_topics)
            ))

        if dry_run:
            self.stdout.write(self.style.NOTICE("Dry-run: chưa ghi gì vào DB."))
            return

        with transaction.atomic():
            for channel, topic in pairs:
                channel.topic = topic
                channel.save(update_fields=["topic"])

        self.stdout.write(self.style.SUCCESS(f"Đã gán group cho {len(pairs)} kênh YouTube."))
