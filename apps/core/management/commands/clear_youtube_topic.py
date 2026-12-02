"""Set the topic of every YouTube channel that uses a given topic name to NULL.

Usage:
    python manage.py clear_youtube_topic allisuddjxk --dry-run   # preview only
    python manage.py clear_youtube_topic allisuddjxk             # apply
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.core.models import Topic, YouTubeChannel


class Command(BaseCommand):
    help = "Đặt topic = NULL cho các kênh YouTube đang gán topic có tên đã cho."

    def add_arguments(self, parser):
        parser.add_argument("topic_name", help="Tên topic (khớp chính xác).")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Chỉ hiển thị các kênh sẽ bị bỏ topic, không ghi vào DB.",
        )

    def handle(self, *args, **options):
        topic_name = options["topic_name"]
        dry_run = options["dry_run"]

        try:
            topic = Topic.objects.get(name=topic_name)
        except Topic.DoesNotExist:
            raise CommandError(f"Không tìm thấy topic tên '{topic_name}'.")

        channels = list(YouTubeChannel.objects.filter(topic=topic).order_by("name"))
        self.stdout.write(f"Topic '{topic.name}': {len(channels)} kênh YouTube đang gán.")

        for channel in channels:
            self.stdout.write(f"  {channel.name} ({channel.channel_id})")

        if not channels:
            self.stdout.write(self.style.WARNING("Không có kênh nào để bỏ topic."))
            return

        if dry_run:
            self.stdout.write(self.style.NOTICE("Dry-run: chưa ghi gì vào DB."))
            return

        with transaction.atomic():
            updated = YouTubeChannel.objects.filter(topic=topic).update(topic=None)

        self.stdout.write(self.style.SUCCESS(f"Đã đặt topic = NULL cho {updated} kênh YouTube."))
