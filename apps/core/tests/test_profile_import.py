"""Tests for importing TikTok profiles from CSV."""
from django.test import TestCase

from apps.core.models import TikTokProfile, Topic, VPS
from apps.core.services.profile_import import import_profiles_from_csv


class ProfileCsvImportTests(TestCase):
    def setUp(self):
        self.vps = VPS.objects.create(name="VPS-HN-1", host="1.2.3.4", api_endpoint="http://1.2.3.4/api")
        self.topic = Topic.objects.create(name="Gaming")

    def test_uses_existing_group_and_vps_by_name(self):
        csv_bytes = "group,profile_name,vps\ngaming,profile_01,vps-hn-1\n".encode("utf-8")

        result = import_profiles_from_csv(csv_bytes)

        self.assertEqual(result.created, 1)
        self.assertEqual(result.topics_created, [])
        profile = TikTokProfile.objects.get(profile_name="profile_01")
        self.assertEqual(profile.topic_id, self.topic.id)
        self.assertEqual(profile.vps_id, self.vps.id)

    def test_creates_missing_group(self):
        csv_bytes = "group,profile_name,vps\nBeauty,profile_02,VPS-HN-1\n".encode("utf-8")

        result = import_profiles_from_csv(csv_bytes)

        self.assertEqual(result.created, 1)
        self.assertEqual(result.topics_created, ["Beauty"])
        self.assertTrue(Topic.objects.filter(name="Beauty").exists())
        self.assertEqual(TikTokProfile.objects.get(profile_name="profile_02").topic.name, "Beauty")

    def test_missing_vps_is_error_not_created(self):
        csv_bytes = "group,profile_name,vps\nGaming,profile_03,VPS-XX\n".encode("utf-8")

        result = import_profiles_from_csv(csv_bytes)

        self.assertEqual(result.created, 0)
        self.assertEqual(len(result.errors), 1)
        self.assertFalse(TikTokProfile.objects.filter(profile_name="profile_03").exists())
        self.assertFalse(VPS.objects.filter(name="VPS-XX").exists())

    def test_skips_existing_profile_on_same_vps(self):
        TikTokProfile.objects.create(profile_name="profile_01", topic=self.topic, vps=self.vps)
        csv_bytes = "group,profile_name,vps\nGaming,profile_01,VPS-HN-1\n".encode("utf-8")

        result = import_profiles_from_csv(csv_bytes)

        self.assertEqual(result.created, 0)
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(TikTokProfile.objects.filter(profile_name="profile_01").count(), 1)

    def test_missing_required_columns_raises(self):
        with self.assertRaises(ValueError):
            import_profiles_from_csv("group,profile_name\nGaming,p1\n".encode("utf-8"))
