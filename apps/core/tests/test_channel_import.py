"""Tests for importing YouTube channels from CSV."""
from django.test import TestCase

from apps.core.models import YouTubeChannel
from apps.core.services.channel_import import import_channels_from_csv


class ChannelCsvImportTests(TestCase):
    def test_imports_link_and_id_with_name(self):
        csv_bytes = (
            "channel_url,channel_id,name\n"
            "https://www.youtube.com/@abc,UCaaaaaaaaaaaaaaaaaaaaaa,Kenh A\n"
        ).encode("utf-8")

        result = import_channels_from_csv(csv_bytes)

        self.assertEqual(result.created, 1)
        ch = YouTubeChannel.objects.get(channel_id="UCaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(ch.name, "Kenh A")
        self.assertEqual(ch.channel_url, "https://www.youtube.com/@abc")

    def test_name_defaults_to_channel_id_and_url_defaults_from_id(self):
        csv_bytes = "id\nUCbbbbbbbbbbbbbbbbbbbbbb\n".encode("utf-8")

        import_channels_from_csv(csv_bytes)

        ch = YouTubeChannel.objects.get(channel_id="UCbbbbbbbbbbbbbbbbbbbbbb")
        self.assertEqual(ch.name, "UCbbbbbbbbbbbbbbbbbbbbbb")
        self.assertEqual(ch.channel_url, "https://www.youtube.com/channel/UCbbbbbbbbbbbbbbbbbbbbbb")

    def test_extracts_id_from_channel_link_when_id_missing(self):
        csv_bytes = "link\nhttps://www.youtube.com/channel/UCcccccccccccccccccccccc\n".encode("utf-8")

        result = import_channels_from_csv(csv_bytes)

        self.assertEqual(result.created, 1)
        self.assertTrue(YouTubeChannel.objects.filter(channel_id="UCcccccccccccccccccccccc").exists())

    def test_skips_existing_and_duplicate_rows(self):
        YouTubeChannel.objects.create(
            channel_id="UCdddddddddddddddddddddd", channel_url="https://x", name="old"
        )
        csv_bytes = (
            "channel_id,name\n"
            "UCdddddddddddddddddddddd,dup db\n"
            "UCeeeeeeeeeeeeeeeeeeeeee,new\n"
            "UCeeeeeeeeeeeeeeeeeeeeee,dup file\n"
        ).encode("utf-8")

        result = import_channels_from_csv(csv_bytes)

        self.assertEqual(result.created, 1)
        self.assertEqual(len(result.skipped), 2)
        self.assertEqual(YouTubeChannel.objects.get(channel_id="UCeeeeeeeeeeeeeeeeeeeeee").name, "new")
        self.assertEqual(YouTubeChannel.objects.get(channel_id="UCdddddddddddddddddddddd").name, "old")

    def test_semicolon_delimiter_bom_and_uppercase_headers(self):
        csv_bytes = "﻿LINK;ID;NAME\nhttps://www.youtube.com/@f;UCffffffffffffffffffffff;Kenh F\n".encode("utf-8")

        result = import_channels_from_csv(csv_bytes)

        self.assertEqual(result.created, 1)
        self.assertEqual(YouTubeChannel.objects.get(channel_id="UCffffffffffffffffffffff").name, "Kenh F")

    def test_cp1252_file_from_excel(self):
        csv_bytes = "channel_id,name\nUCgggggggggggggggggggggg,Kênh G\n".encode("cp1252", errors="strict")

        import_channels_from_csv(csv_bytes)

        self.assertEqual(YouTubeChannel.objects.get(channel_id="UCgggggggggggggggggggggg").name, "Kênh G")

    def test_row_without_id_is_reported_as_error(self):
        csv_bytes = "channel_url,channel_id\nhttps://www.youtube.com/@noid,\n".encode("utf-8")

        result = import_channels_from_csv(csv_bytes)

        self.assertEqual(result.created, 0)
        self.assertEqual(len(result.errors), 1)

    def test_missing_required_columns_raises(self):
        with self.assertRaises(ValueError):
            import_channels_from_csv("name\nfoo\n".encode("utf-8"))
