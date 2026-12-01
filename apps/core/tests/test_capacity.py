"""Tests for capacity: per-profile 24h upload windows, reservations, and per-VPS concurrency.

Requires Postgres (select_for_update) and Redis (semaphore).
"""
import uuid
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.models.topic import Topic
from apps.core.models.vps import VPS
from apps.core.services import vps_semaphore
from apps.core.services.capacity import (
    REASON_COOLDOWN,
    REASON_OK,
    REASON_PROFILE_LIMIT,
    expire_closed_windows,
    release_upload_slot,
    reserve_upload_slot,
    topic_remaining_capacity,
)


class CapacityTestBase(TestCase):
    def setUp(self):
        self.topic = Topic.objects.create(name="Topic A", slug="topic-a")
        self.vps = VPS.objects.create(name="VPS 1", host="h1", api_endpoint="http://h1")
        self.p1 = self.make_profile("p1", limit=3)
        self.p2 = self.make_profile("p2", limit=3)

    def make_profile(self, name, limit):
        return TikTokProfile.objects.create(
            profile_name=name,
            topic=self.topic,
            vps=self.vps,
            daily_video_limit=limit,
        )

    def reload(self, profile):
        return TikTokProfile.objects.get(id=profile.id)


class WindowTests(CapacityTestBase):
    def test_first_upload_opens_window(self):
        before = timezone.now()
        res, reason = reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        self.assertEqual(reason, REASON_OK)
        p = self.reload(self.p1)
        self.assertIsNotNone(p.window_started_at)
        self.assertGreaterEqual(p.window_started_at, before)
        self.assertEqual(p.window_resets_at(), p.window_started_at + timedelta(hours=24))
        self.assertEqual(p.videos_today, 1)

    def test_limit_applies_inside_window(self):
        self.p1.window_started_at = timezone.now() - timedelta(hours=1)
        self.p1.videos_today = 3
        self.p1.save()
        res, reason = reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        self.assertIsNone(res)
        self.assertEqual(reason, REASON_PROFILE_LIMIT)

    def test_window_closes_after_24h_and_counter_resets(self):
        # Window opened 24h + 1 min ago with the limit fully used: the next upload opens a new window
        opened = timezone.now() - timedelta(hours=24, minutes=1)
        self.p1.window_started_at = opened
        self.p1.videos_today = 3
        self.p1.save()
        self.assertEqual(self.reload(self.p1).remaining_in_window(), 3)

        res, reason = reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        self.assertEqual(reason, REASON_OK)
        p = self.reload(self.p1)
        self.assertEqual(p.videos_today, 1)
        self.assertGreater(p.window_started_at, opened)

    def test_window_is_not_tied_to_calendar_day(self):
        # Window opened 20h ago (e.g. 21:00 yesterday) is still open: the limit keeps applying
        opened = timezone.now() - timedelta(hours=20)
        self.p1.window_started_at = opened
        self.p1.videos_today = 3
        self.p1.save()
        p = self.reload(self.p1)
        self.assertEqual(p.window_resets_at(), opened + timedelta(hours=24))
        self.assertEqual(p.remaining_in_window(), 0)
        self.assertEqual(reserve_upload_slot(self.p1.id, bypass_cooldown=True)[1], REASON_PROFILE_LIMIT)

    def test_release_resets_window_when_no_uploads_left(self):
        res, _ = reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        release_upload_slot(res)
        p = self.reload(self.p1)
        self.assertEqual(p.videos_today, 0)
        self.assertIsNone(p.window_started_at)
        self.assertIsNone(p.last_upload_at)

    def test_release_keeps_window_when_other_uploads_remain(self):
        res1, _ = reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        window = self.reload(self.p1).window_started_at
        release_upload_slot(res1)
        p = self.reload(self.p1)
        self.assertEqual(p.videos_today, 1)
        self.assertEqual(p.window_started_at, window)

    def test_expire_closed_windows_only_touches_closed_ones(self):
        now = timezone.now()
        self.p1.window_started_at = now - timedelta(hours=25)
        self.p1.videos_today = 3
        self.p1.save()
        self.p2.window_started_at = now - timedelta(hours=2)
        self.p2.videos_today = 2
        self.p2.save()

        self.assertEqual(expire_closed_windows(now), 1)
        p1, p2 = self.reload(self.p1), self.reload(self.p2)
        self.assertEqual((p1.videos_today, p1.window_started_at), (0, None))
        self.assertEqual(p2.videos_today, 2)

    def test_cooldown_blocks_unless_bypassed(self):
        self.p1.last_upload_at = timezone.now() - timedelta(seconds=30)
        self.p1.window_started_at = self.p1.last_upload_at
        self.p1.videos_today = 1
        self.p1.save()
        res, reason = reserve_upload_slot(self.p1.id, bypass_cooldown=False)
        self.assertIsNone(res)
        self.assertEqual(reason, REASON_COOLDOWN)
        self.assertEqual(reserve_upload_slot(self.p1.id, bypass_cooldown=True)[1], REASON_OK)

    def test_inactive_profile_is_refused(self):
        self.p1.is_active = False
        self.p1.save()
        self.assertIsNone(reserve_upload_slot(self.p1.id, bypass_cooldown=True)[0])


class ConcurrencyPerVpsTests(CapacityTestBase):
    """Concurrent uploads per VPS are limited by VPS.max_concurrent_uploads via Redis."""

    def setUp(self):
        super().setUp()
        self.vps_key = f"test-{uuid.uuid4().hex}"
        try:
            vps_semaphore._get_redis().ping()
        except Exception:
            self.skipTest("Redis not available")

    def tearDown(self):
        r = vps_semaphore._get_redis()
        for key in r.keys(f"vps:{self.vps_key}:slot:*"):
            r.delete(key)

    def test_vps_limit_caps_running_profiles(self):
        self.vps.max_concurrent_uploads = 2
        self.vps.save()
        ok1, t1 = vps_semaphore.acquire(self.vps_key, max_slots=self.vps.max_concurrent_uploads)
        ok2, t2 = vps_semaphore.acquire(self.vps_key, max_slots=self.vps.max_concurrent_uploads)
        ok3, _ = vps_semaphore.acquire(self.vps_key, max_slots=self.vps.max_concurrent_uploads)
        self.assertTrue(ok1 and ok2)
        self.assertFalse(ok3)

        vps_semaphore.release(self.vps_key, t1)
        ok4, _ = vps_semaphore.acquire(self.vps_key, max_slots=self.vps.max_concurrent_uploads)
        self.assertTrue(ok4)


class PlannerTests(CapacityTestBase):
    def test_remaining_in_window_follows_profile_limit(self):
        self.assertEqual(self.reload(self.p1).remaining_in_window(), 3)
        reserve_upload_slot(self.p1.id, bypass_cooldown=True)
        self.assertEqual(self.reload(self.p1).remaining_in_window(), 2)

    def test_topic_capacity_subtracts_pending_videos(self):
        from apps.core.models.video import Video
        from apps.core.models.youtube_channel import YouTubeChannel

        self.assertEqual(topic_remaining_capacity(self.topic), 6)
        channel = YouTubeChannel.objects.create(name="ch", channel_id="UC1", topic=self.topic)
        Video.objects.create(video_id="v1", video_url="http://x", topic=self.topic, youtube_channel=channel)
        self.assertEqual(topic_remaining_capacity(self.topic), 5)


class ClaimUploadTargetTests(CapacityTestBase):
    """claim_upload_target(): start now on any VPS with a free slot, never above the limit."""

    def setUp(self):
        super().setUp()
        try:
            self.redis = vps_semaphore._get_redis()
            self.redis.ping()
        except Exception:
            self.skipTest("Redis not available")
        self.vps.max_concurrent_uploads = 1
        self.vps.save()
        self.vps2 = VPS.objects.create(
            name="VPS 2", host="h2", api_endpoint="http://h2", max_concurrent_uploads=1
        )
        self.p3 = TikTokProfile.objects.create(
            profile_name="p3", topic=self.topic, vps=self.vps2, daily_video_limit=3
        )

    def tearDown(self):
        for vps in (self.vps, self.vps2):
            for key in self.redis.keys(f"vps:{vps.id}:slot:*"):
                self.redis.delete(key)
        for p in (self.p1, self.p2, self.p3):
            self.redis.delete(f"profile:{p.id}:busy")

    def claim(self):
        from apps.core.services.distributor import claim_upload_target

        return claim_upload_target(self.topic)

    def test_never_exceeds_vps_limit_and_uses_other_vps(self):
        claims = [self.claim(), self.claim()]
        self.assertTrue(all(claims))
        # One upload per VPS (limit 1 each), on different VPSes
        self.assertEqual({c.profile.vps_id for c in claims}, {self.vps.id, self.vps2.id})
        self.assertEqual(vps_semaphore.get_active_count(str(self.vps.id)), 1)
        self.assertEqual(vps_semaphore.get_active_count(str(self.vps2.id)), 1)

        # Both VPSes full: a third video has to wait, and nothing stays reserved for it
        self.assertIsNone(self.claim())
        self.assertEqual(sum(self.reload(p).videos_today for p in (self.p1, self.p2, self.p3)), 2)

    def test_slot_is_reusable_as_soon_as_upload_ends(self):
        first, second = self.claim(), self.claim()
        self.assertIsNone(self.claim())

        on_vps1 = first if first.profile.vps_id == self.vps.id else second
        on_vps1.release_locks()

        # The freed slot on VPS 1 is taken by the profile there that is not on cooldown
        third = self.claim()
        self.assertIsNotNone(third)
        self.assertEqual(third.profile.vps_id, self.vps.id)
        self.assertNotEqual(third.profile.id, on_vps1.profile.id)

    def test_cancel_gives_back_slot_lock_and_reservation(self):
        claim = self.claim()
        profile_id = claim.profile.id
        claim.cancel()
        p = TikTokProfile.objects.get(id=profile_id)
        self.assertEqual(p.videos_today, 0)
        self.assertIsNone(p.last_upload_at)
        self.assertFalse(vps_semaphore.is_profile_busy(str(profile_id)))
        self.assertEqual(vps_semaphore.get_active_count(str(p.vps_id)), 0)
