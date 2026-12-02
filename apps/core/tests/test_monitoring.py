"""Tests for the stale-profile check: profiles with no upload in the last 24h."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.core.models.system_config import SystemConfig
from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.models.topic import Topic
from apps.core.models.video import Video
from apps.core.models.vps import VPS
from apps.core.models.youtube_channel import YouTubeChannel
from apps.core.services.monitoring import stale_profiles
from apps.core.tasks.monitoring import STALE_REPORT_KEY, check_stale_profiles


class StaleProfileTests(TestCase):
    def setUp(self):
        self.topic = Topic.objects.create(name="Topic A", slug="topic-a")
        self.vps = VPS.objects.create(name="VPS 1", host="h1", api_endpoint="http://h1")
        self.channel = YouTubeChannel.objects.create(name="ch", channel_id="UC1", topic=self.topic)
        self.recent = self.make_profile("recent")
        self.old = self.make_profile("old")
        self.never = self.make_profile("never")

        now = timezone.now()
        self.make_upload(self.recent, now - timedelta(hours=1))
        self.make_upload(self.old, now - timedelta(hours=25))

    def make_profile(self, name, is_active=True):
        return TikTokProfile.objects.create(
            profile_name=name, topic=self.topic, vps=self.vps, daily_video_limit=5, is_active=is_active,
        )

    def make_upload(self, profile, uploaded_at):
        Video.objects.create(
            video_id=f"v-{profile.profile_name}-{uploaded_at.timestamp()}",
            video_url="http://x",
            youtube_channel=self.channel,
            topic=self.topic,
            status=Video.Status.UPLOADED,
            uploaded_to_profile=profile,
            uploaded_at=uploaded_at,
        )

    def test_recent_upload_is_not_stale(self):
        names = [p.profile_name for p in stale_profiles()]
        self.assertNotIn("recent", names)

    def test_upload_older_than_24h_is_stale(self):
        names = [p.profile_name for p in stale_profiles()]
        self.assertIn("old", names)

    def test_profile_never_uploaded_is_stale(self):
        names = [p.profile_name for p in stale_profiles()]
        self.assertIn("never", names)

    def test_inactive_profile_is_ignored(self):
        self.never.is_active = False
        self.never.save()
        names = [p.profile_name for p in stale_profiles()]
        self.assertNotIn("never", names)

    def test_job_stores_report_and_returns_count(self):
        count = check_stale_profiles()
        self.assertEqual(count, 2)
        report = SystemConfig.objects.get(key=STALE_REPORT_KEY).value
        self.assertIn("2 profile không upload quá 24h", report)
        self.assertIn("old", report)
        self.assertIn("never", report)
        self.assertNotIn("recent", report)
