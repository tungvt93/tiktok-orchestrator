"""Set topic = NULL for YouTube channels whose topic has NO TikTok profile linked to it.

A topic counts as "linked" if at least one TikTokProfile (active or not) uses it.

Usage:
    python manage.py clear_orphan_youtube_topics --dry-run   # preview only
    python manage.py clear_orphan_youtube_topics             # apply
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count

from apps.core.models import Topic, YouTubeChannel


class Command(BaseCommand):
    help = "Đặt topic = NULL cho kênh YouTube có topic không liên kết với profile TikTok nào."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Chỉ hiển thị kênh và topic sẽ bị bỏ, không ghi vào DB.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]

        orphan_topics = list(
            Topic.objects.annotate(profile_total=Count("tiktok_profiles"))
            .filter(profile_total=0)
            .order_by("name")
        )
        if not orphan_topics:
            self.stdout.write(self.style.WARNING("Không có topic nào thiếu profile TikTok."))
            return

        channels = list(
            YouTubeChannel.objects.filter(topic__in=orphan_topics)
            .select_related("topic")
            .order_by("topic__name", "name")
        )

        self.stdout.write(f"Topic không có profile TikTok: {len(orphan_topics)}")
        for topic in orphan_topics:
            self.stdout.write(f"  - {topic.name}")

        self.stdout.write(f"Kênh YouTube sẽ bị bỏ topic: {len(channels)}")
        for channel in channels:
            self.stdout.write(f"  {channel.name} ({channel.channel_id}) ← {channel.topic.name}")

        if not channels:
            self.stdout.write(self.style.WARNING("Không có kênh nào để bỏ topic."))
            return

        if dry_run:
            self.stdout.write(self.style.NOTICE("Dry-run: chưa ghi gì vào DB."))
            return

        with transaction.atomic():
            updated = YouTubeChannel.objects.filter(topic__in=orphan_topics).update(topic=None)

        self.stdout.write(self.style.SUCCESS(f"Đã đặt topic = NULL cho {updated} kênh YouTube."))
