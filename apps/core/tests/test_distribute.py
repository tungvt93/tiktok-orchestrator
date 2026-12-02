"""Tests for the distribution queue: FIFO order, max wait, no-topic failure.

Requires Postgres and Redis (dispatch lock).
"""
from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from apps.core.models.topic import Topic
from apps.core.models.video import Video
from apps.core.models.youtube_channel import YouTubeChannel
from apps.core.services import vps_semaphore
from apps.core.tasks import distribute
from apps.core.tasks.distribute import dispatch_pending


def _make_claim():
    return Mock(
        profile=Mock(id="00000000-0000-0000-0000-000000000001"),
        slot_token="tok",
        reservation=Mock(previous_last_upload_at=None, previous_window_started_at=None),
        cancel=Mock(),
    )


class DistributeQueueTests(TestCase):
    def setUp(self):
        try:
            vps_semaphore._get_redis().ping()
        except Exception:
            self.skipTest("Redis not available")
        self.topic = Topic.objects.create(name="Topic A", slug="topic-a")
        self.channel = YouTubeChannel.objects.create(name="ch", channel_id="UC1", topic=self.topic)
        self.channel_no_topic = YouTubeChannel.objects.create(name="ch2", channel_id="UC2", topic=None)
        self.redis = vps_semaphore._get_redis()
        self.redis.delete(distribute.DISPATCH_LOCK_KEY, distribute.DISPATCH_RERUN_KEY)

    def tearDown(self):
        self.redis.delete(distribute.DISPATCH_LOCK_KEY, distribute.DISPATCH_RERUN_KEY)

    def make_video(self, vid, channel, created_minutes_ago=0):
        video = Video.objects.create(video_id=vid, video_url=f"http://x/{vid}", youtube_channel=channel)
        Video.objects.filter(id=video.id).update(created_at=timezone.now() - timedelta(minutes=created_minutes_ago))
        return Video.objects.get(id=video.id)

    @patch("apps.core.tasks.distribute.claim_upload_target")
    def test_video_without_topic_fails_without_claiming(self, claim_mock):
        video = self.make_video("no-topic", self.channel_no_topic)
        dispatch_pending()
        video.refresh_from_db()
        self.assertEqual(video.status, Video.Status.FAILED)
        self.assertEqual(video.error_log, "Video/Channel has no topic assigned")
        claim_mock.assert_not_called()

    @patch("apps.core.tasks.distribute.upload_claimed_video.delay")
    @patch("apps.core.tasks.distribute.claim_upload_target", return_value=None)
    def test_video_older_than_max_wait_fails(self, _claim, _upload):
        video = self.make_video("too-old", self.channel, created_minutes_ago=1441)
        dispatch_pending()
        video.refresh_from_db()
        self.assertEqual(video.status, Video.Status.FAILED)
        self.assertIn("No upload slot within", video.error_log)

    @patch("apps.core.tasks.distribute.upload_claimed_video.delay")
    @patch("apps.core.tasks.distribute.claim_upload_target")
    def test_oldest_video_is_dispatched_first_and_others_keep_waiting(self, claim_mock, upload_delay):
        older = self.make_video("older", self.channel, created_minutes_ago=30)
        newer = self.make_video("newer", self.channel, created_minutes_ago=1)
        # Only one profile can upload right now
        claim_mock.side_effect = [_make_claim(), None]

        dispatch_pending()

        upload_delay.assert_called_once()
        dispatched_video_id = upload_delay.call_args[0][0]
        self.assertEqual(dispatched_video_id, str(older.id))
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.status, Video.Status.PROCESSING)
        self.assertEqual(newer.status, Video.Status.PENDING)

    @patch("apps.core.tasks.distribute.upload_claimed_video.delay")
    @patch("apps.core.tasks.distribute.claim_upload_target", return_value=None)
    def test_video_without_free_profile_stays_pending(self, _claim, upload_delay):
        video = self.make_video("waiting", self.channel, created_minutes_ago=5)
        dispatch_pending()
        video.refresh_from_db()
        self.assertEqual(video.status, Video.Status.PENDING)
        upload_delay.assert_not_called()
