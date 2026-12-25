"""Tests for the reassign_youtube_topics management command."""
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.core.models import Topic, Video, YouTubeChannel


class ReassignYoutubeTopicsTests(TestCase):
    def setUp(self):
        self.t1 = Topic.objects.create(name="T1", slug="t1")
        self.t2 = Topic.objects.create(name="T2", slug="t2")
        self._n = 0

    def _channel(self, cid, videos, topic=None):
        ch = YouTubeChannel.objects.create(channel_id=cid, name=cid, channel_url=f"https://y/{cid}", topic=topic)
        for _ in range(videos):
            self._n += 1
            Video.objects.create(
                video_id=f"v{self._n}", video_url=f"https://y/v{self._n}",
                youtube_channel=ch, status=Video.Status.UPLOADED,
            )
        return ch

    def _run(self, *args):
        out = StringIO()
        call_command("reassign_youtube_topics", *args, stdout=out)
        return out.getvalue()

    def _topic_of(self, ch):
        ch.refresh_from_db()
        return ch.topic_id

    def test_moves_topic_from_fewest_to_most_videos(self):
        small = self._channel("small", 1, self.t1)
        mid = self._channel("mid", 4, self.t2)
        big = self._channel("big", 10)
        bigger = self._channel("bigger", 20)

        self._run()

        # fewest-video donor goes to the busiest receiver
        self.assertEqual(self._topic_of(bigger), self.t1.id)
        self.assertEqual(self._topic_of(big), self.t2.id)
        self.assertIsNone(self._topic_of(small))
        self.assertIsNone(self._topic_of(mid))

    def test_min_gain_stops_pairing(self):
        donor = self._channel("donor", 5, self.t1)
        receiver = self._channel("receiver", 7)

        self._run("--min-gain", "3")

        self.assertEqual(self._topic_of(donor), self.t1.id)
        self.assertIsNone(self._topic_of(receiver))

    def test_receiver_must_have_more_videos(self):
        donor = self._channel("donor", 5, self.t1)
        receiver = self._channel("receiver", 5)

        self._run()

        self.assertEqual(self._topic_of(donor), self.t1.id)
        self.assertIsNone(self._topic_of(receiver))

    def test_max_videos_and_limit(self):
        small = self._channel("small", 1, self.t1)
        busy = self._channel("busy", 8, self.t2)
        r1 = self._channel("r1", 30)
        r2 = self._channel("r2", 20)

        self._run("--max-videos", "3")
        self.assertEqual(self._topic_of(r1), self.t1.id)
        self.assertEqual(self._topic_of(busy), self.t2.id)  # above --max-videos: kept
        self.assertIsNone(self._topic_of(r2))
        self.assertIsNone(self._topic_of(small))

    def test_days_counts_only_recent_videos(self):
        donor = self._channel("donor", 2, self.t1)
        receiver = self._channel("receiver", 10)
        Video.objects.filter(youtube_channel=receiver).update(created_at=timezone.now() - timedelta(days=60))

        self._run("--days", "30")

        self.assertEqual(self._topic_of(donor), self.t1.id)
        self.assertIsNone(self._topic_of(receiver))

    def test_dry_run_writes_nothing_and_warns_about_pending(self):
        donor = self._channel("donor", 0, self.t1)
        Video.objects.create(video_id="p1", video_url="https://y/p1", youtube_channel=donor)  # PENDING
        receiver = self._channel("receiver", 9)

        out = self._run("--dry-run")

        self.assertIn("Dry-run", out)
        self.assertIn("1 video PENDING", out)
        self.assertEqual(self._topic_of(donor), self.t1.id)
        self.assertIsNone(self._topic_of(receiver))
