"""VPS & Profile concurrency semaphore — limits simultaneous uploads per VPS and profile via Redis."""
import logging
import uuid

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

# Lua script for atomic acquire of independent slot key
_ACQUIRE_SCRIPT = """
local pattern = KEYS[1]
local slot_key = KEYS[2]
local max_slots = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])

local keys = redis.call('KEYS', pattern)
if #keys < max_slots then
    redis.call('SET', slot_key, 1, 'EX', ttl)
    return 1
else
    return 0
end
"""

DEFAULT_HOLD_SECONDS = 600  # 10 minutes default hold time per slot


def _default_hold_seconds() -> int:
    """TTL of a slot / profile lock when the caller does not give one.

    Callers release explicitly when the upload ends; the TTL only frees the
    slot if a worker dies. It must outlive the longest possible upload,
    otherwise the slot expires mid-upload and the VPS runs more profiles than
    max_concurrent_uploads.
    """
    from apps.core.services.vps_client import UPLOAD_TIMEOUT_SECONDS

    configured = getattr(settings, "VPS_SLOT_HOLD_SECONDS", DEFAULT_HOLD_SECONDS)
    return max(int(configured), UPLOAD_TIMEOUT_SECONDS + 60)



def _get_redis():
    """Get a Redis connection from the configured URL."""
    redis_url = getattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
    if "redis:6379" in redis_url:
        redis_url = redis_url.replace("redis:6379", "127.0.0.1:6379")
    return redis.Redis.from_url(redis_url)



def acquire(
    vps_id: str,
    max_slots: int | None = None,
    hold_seconds: int | None = None,
) -> tuple[bool, str | None]:
    """
    Try to acquire an upload slot on a VPS.

    Args:
        vps_id: UUID string of the VPS.
        max_slots: Max concurrent uploads per VPS (default from settings or 1).
        hold_seconds: Holding duration in seconds (default from settings or 300s).

    Returns:
        tuple[bool, str | None]: (True, slot_token) if slot acquired, (False, None) if VPS at capacity.
    """
    if max_slots is None:
        max_slots = getattr(settings, "VPS_MAX_CONCURRENT_UPLOADS", 1)

    if hold_seconds is None:
        hold_seconds = _default_hold_seconds()

    token = uuid.uuid4().hex
    pattern = f"vps:{vps_id}:slot:*"
    slot_key = f"vps:{vps_id}:slot:{token}"

    try:
        r = _get_redis()
        result = r.eval(_ACQUIRE_SCRIPT, 2, pattern, slot_key, max_slots, hold_seconds)

        if result == 1:
            logger.debug("VPS %s: slot acquired (token: %s, hold: %ss)", vps_id, token, hold_seconds)
            return True, token
        else:
            logger.debug("VPS %s: at capacity (%s slots active)", vps_id, max_slots)
            return False, None
    except Exception as exc:
        logger.warning("Redis error acquiring VPS semaphore for VPS %s: %s", vps_id, exc)
        # Fallback: if Redis is unavailable, allow progress but log warning
        return True, token


def release(vps_id: str, token: str | None = None) -> bool:
    """
    Release an upload slot on a VPS early (e.g. on immediate API failure).

    Args:
        vps_id: UUID string of the VPS.
        token: Specific slot token to release. If None, releases any active slot.

    Returns:
        True if slot was deleted/released, False otherwise.
    """
    try:
        r = _get_redis()
        if token:
            slot_key = f"vps:{vps_id}:slot:{token}"
            deleted = r.delete(slot_key)
            logger.debug("VPS %s: slot token %s released (deleted: %s)", vps_id, token, deleted)
            return bool(deleted)
        else:
            keys = r.keys(f"vps:{vps_id}:slot:*")
            if keys:
                r.delete(keys[0])
                logger.debug("VPS %s: released 1 slot key early", vps_id)
                return True
            return False
    except Exception as exc:
        logger.warning("Redis error releasing VPS semaphore for VPS %s: %s", vps_id, exc)
        return False


def get_active_count(vps_id: str) -> int:
    """Return current active upload count for a VPS (for monitoring)."""
    try:
        r = _get_redis()
        keys = r.keys(f"vps:{vps_id}:slot:*")
        return len(keys)
    except Exception:
        return 0


def has_free_slot(vps_id: str, max_slots: int | None = None) -> bool:
    """Cheap, non-binding check that a VPS is below its concurrency limit.

    Only a hint for skipping full VPSes; acquire() remains the authority.
    """
    if max_slots is None:
        max_slots = getattr(settings, "VPS_MAX_CONCURRENT_UPLOADS", 1)
    try:
        r = _get_redis()
        return len(r.keys(f"vps:{vps_id}:slot:*")) < max_slots
    except Exception:
        return True


def is_profile_busy(profile_id: str) -> bool:
    """Check if a TikTok profile is currently in an active upload session."""
    try:
        r = _get_redis()
        return bool(r.exists(f"profile:{profile_id}:busy"))
    except Exception:
        return False


def acquire_profile_lock(profile_id: str, hold_seconds: int | None = None) -> bool:
    """Lock a TikTok profile during an active upload session."""
    if hold_seconds is None:
        hold_seconds = _default_hold_seconds()
    try:
        r = _get_redis()
        key = f"profile:{profile_id}:busy"
        acquired = r.set(key, 1, ex=hold_seconds, nx=True)
        return bool(acquired)
    except Exception as exc:
        logger.warning("Redis error locking profile %s: %s", profile_id, exc)
        return True


def release_profile_lock(profile_id: str) -> bool:
    """Release a TikTok profile lock early."""
    try:
        r = _get_redis()
        key = f"profile:{profile_id}:busy"
        deleted = r.delete(key)
        return bool(deleted)
    except Exception:
        return False
