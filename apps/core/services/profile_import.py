"""Import TikTok profiles from a CSV file.

Expected columns (header names are case-insensitive):
    - group:         group | topic                 (Topic name; created if it does not exist)
    - profile name:  profile_name | profile | name (required)
    - vps:           vps | vps_name                (VPS name; must already exist)

Matching is by name, case-insensitive. A row whose profile_name already exists on the
same VPS is skipped, so re-importing the same file does not create duplicates.
"""
import csv
import io
from dataclasses import dataclass, field

from django.db import transaction

from apps.core.models import TikTokProfile, Topic, VPS

GROUP_HEADERS = ("group", "topic")
PROFILE_HEADERS = ("profile_name", "profile", "name")
VPS_HEADERS = ("vps", "vps_name")


@dataclass
class ProfileImportResult:
    created: int = 0
    topics_created: list[str] = field(default_factory=list)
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


def _index_by_name(objects) -> dict[str, list]:
    index: dict[str, list] = {}
    for obj in objects:
        index.setdefault(obj.name.strip().casefold(), []).append(obj)
    return index


def import_profiles_from_csv(raw: bytes) -> ProfileImportResult:
    """Create TikTokProfile rows from CSV bytes.

    Raises ValueError if the header lacks the required columns.
    """
    text = _decode(raw)
    reader = csv.DictReader(io.StringIO(text), delimiter=_detect_delimiter(text))

    original = {(h or "").strip().lower(): h for h in (reader.fieldnames or []) if h}
    group_col = _find_header(original, GROUP_HEADERS)
    profile_col = _find_header(original, PROFILE_HEADERS)
    vps_col = _find_header(original, VPS_HEADERS)

    missing = [name for name, col in (("group", group_col), ("profile_name", profile_col), ("vps", vps_col)) if col is None]
    if missing:
        raise ValueError(
            "File CSV thiếu cột bắt buộc: " + ", ".join(missing)
            + ". Cần có các cột: group, profile_name, vps."
        )

    result = ProfileImportResult()
    topics_by_name = _index_by_name(Topic.objects.all())
    vps_by_name = _index_by_name(VPS.objects.all())
    existing = set(
        TikTokProfile.objects.values_list("profile_name", "vps_id")
    )
    seen_in_file: set[tuple[str, str]] = set()

    with transaction.atomic():
        for line_no, row in enumerate(reader, start=2):
            def cell(col):
                value = row.get(col)
                return value.strip() if isinstance(value, str) else ""

            group_name = cell(group_col)
            profile_name = cell(profile_col)
            vps_name = cell(vps_col)

            if not (group_name or profile_name or vps_name):
                continue  # blank row
            if not profile_name:
                result.errors.append(f"Dòng {line_no}: thiếu profile_name")
                continue
            if not group_name:
                result.errors.append(f"Dòng {line_no} ({profile_name}): thiếu group")
                continue
            if not vps_name:
                result.errors.append(f"Dòng {line_no} ({profile_name}): thiếu vps")
                continue

            # VPS must already exist: it needs host/endpoint details we cannot guess.
            vps_matches = vps_by_name.get(vps_name.casefold(), [])
            if not vps_matches:
                result.errors.append(f"Dòng {line_no} ({profile_name}): không tìm thấy VPS '{vps_name}'")
                continue
            if len(vps_matches) > 1:
                result.errors.append(f"Dòng {line_no} ({profile_name}): có nhiều VPS tên '{vps_name}', hãy đổi tên trùng")
                continue
            vps = vps_matches[0]

            # Group is created when missing.
            topic_matches = topics_by_name.get(group_name.casefold(), [])
            if len(topic_matches) > 1:
                result.errors.append(f"Dòng {line_no} ({profile_name}): có nhiều group tên '{group_name}'")
                continue
            if topic_matches:
                topic = topic_matches[0]
            else:
                topic = Topic.objects.create(name=group_name[:255])
                topics_by_name.setdefault(group_name.casefold(), []).append(topic)
                result.topics_created.append(topic.name)

            key = (profile_name[:255], str(vps.id))
            if key in existing or key in seen_in_file:
                result.skipped.append(f"Dòng {line_no}: profile '{profile_name}' đã có trên VPS '{vps.name}'")
                continue
            seen_in_file.add(key)

            TikTokProfile.objects.create(
                profile_name=profile_name[:255],
                topic=topic,
                vps=vps,
            )
            result.created += 1

    return result
