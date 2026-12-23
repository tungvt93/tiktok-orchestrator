"""Tests for exporting YouTube channels without a topic to CSV."""
import csv
import io

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.core.models import Topic, Video, YouTubeChannel
from apps.core.services.channel_export import export_channels_without_topic_csv


def _rows(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


class ChannelWithoutTopicExportTests(TestCase):
    def setUp(self):
        topic = Topic.objects.create(name="Topic A", slug="topic-a")
        self.few = YouTubeChannel.objects.create(channel_id="UCfew", name="Kênh ít", channel_url="https://y/few")
        self.many = YouTubeChannel.objects.create(channel_id="UCmany", name="Kênh nhiều", channel_url="https://y/many")
        YouTubeChannel.objects.create(channel_id="UCtopic", name="Có topic", channel_url="https://y/t", topic=topic)
        for i in range(3):
            Video.objects.create(video_id=f"m{i}", video_url=f"https://y/m{i}", youtube_channel=self.many)
        Video.objects.create(video_id="f0", video_url="https://y/f0", youtube_channel=self.few)

    def test_lists_only_channels_without_topic_most_videos_first(self):
        data = export_channels_without_topic_csv()

        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))  # BOM for Excel
        rows = _rows(data)
        self.assertEqual(rows[0], ["name", "channel_id", "channel_url", "is_active", "video_count", "created_at"])
        self.assertEqual([(r[1], r[4]) for r in rows[1:]], [("UCmany", "3"), ("UCfew", "1")])
        self.assertEqual(rows[1][0], "Kênh nhiều")

    def test_admin_download(self):
        admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
        self.client.force_login(admin)

        resp = self.client.get(reverse("admin:youtubechannel_export_no_topic_csv"))

        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment;", resp["Content-Disposition"])
        self.assertEqual(len(_rows(resp.content)), 3)

    def test_admin_download_requires_login(self):
        resp = self.client.get(reverse("admin:youtubechannel_export_no_topic_csv"))
        self.assertEqual(resp.status_code, 302)
