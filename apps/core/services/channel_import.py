"""Import YouTube channels from a CSV file.

Expected columns (header names are case-insensitive):
    - link column:  channel_url | link | url          (optional if id is given)
    - id column:    channel_id  | id                   (required, or extracted from a /channel/UC... link)
    - name column:  name | channel_name                (optional, defaults to the channel id)

Delimiter (",", ";" or tab) and encoding (UTF-8 with or without BOM, falling back to
cp1252 — what Excel on Windows usually writes) are detected automatically.
"""
import csv
import io
import re
from dataclasses import dataclass, field

from django.db import transaction

from apps.core.models import YouTubeChannel

LINK_HEADERS = ("channel_url", "link", "url")
ID_HEADERS = ("channel_id", "id")
NAME_HEADERS = ("name", "channel_name")

_CHANNEL_PATH_RE = re.compile(r"youtube\.com/channel/(UC[\w-]+)", re.IGNORECASE)


@dataclass
class ChannelImportResult:
    created: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _detect_delimiter(text: str) -> str:
    first_line = text.splitlines()[0] if text.strip() else ""
    counts = {d: first_line.count(d) for d in (",", ";", "\t")}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else ","


def _find_header(headers: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        if candidate in headers:
            return headers[candidate]
    return None


def import_channels_from_csv(raw: bytes) -> ChannelImportResult:
    """Create YouTubeChannel rows from CSV bytes.

    Rows whose channel_id already exists (in the DB or earlier in the file) are skipped.
    Raises ValueError if the file has no usable header or no rows to read.
    """
    text = _decode(raw)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))

    # Map normalized header name -> original header so row lookups use the real key.
    original = {(h or "").strip().lower(): h for h in (reader.fieldnames or []) if h}

    link_col = _find_header(original, LINK_HEADERS)
    id_col = _find_header(original, ID_HEADERS)
    name_col = _find_header(original, NAME_HEADERS)

    if id_col is None and link_col is None:
        raise ValueError(
            "File CSV phải có cột id kênh (channel_id hoặc id) và/hoặc cột link (channel_url hoặc link)."
        )

    result = ChannelImportResult()
    existing_ids = set(YouTubeChannel.objects.values_list("channel_id", flat=True))
    seen_in_file: set[str] = set()

    with transaction.atomic():
        for line_no, row in enumerate(reader, start=2):
            def cell(col):
                if col is None:
                    return ""
                value = row.get(col)
                return value.strip() if isinstance(value, str) else ""

            url = cell(link_col)
            channel_id = cell(id_col)
            name = cell(name_col)

            if not channel_id and url:
                match = _CHANNEL_PATH_RE.search(url)
                if match:
                    channel_id = match.group(1)

            if not channel_id:
                if url or name:
                    result.errors.append(f"Dòng {line_no}: thiếu id kênh (link: {url or '—'})")
                continue  # fully blank row

            if channel_id in existing_ids or channel_id in seen_in_file:
                result.skipped.append(f"Dòng {line_no}: {channel_id} đã tồn tại")
                continue

            seen_in_file.add(channel_id)
            YouTubeChannel.objects.create(
                channel_id=channel_id[:255],
                channel_url=(url or f"https://www.youtube.com/channel/{channel_id}")[:500],
                name=(name or channel_id)[:255],
            )
            result.created += 1

    return result
