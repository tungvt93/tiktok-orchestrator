import unittest
from apps.core.services import vps_semaphore


class VPSSemaphoreTest(unittest.TestCase):
    def test_acquire_and_release(self):
        vps_id = "test-vps-123"
        try:
            # Clear any leftover keys
            r = vps_semaphore._get_redis()
            for key in r.keys(f"vps:{vps_id}:slot:*"):
                r.delete(key)
        except Exception:
            self.skipTest("Redis not available for integration test")

        # Acquire up to max (3)
        res1, t1 = vps_semaphore.acquire(vps_id, max_slots=3, hold_seconds=10)
        res2, t2 = vps_semaphore.acquire(vps_id, max_slots=3, hold_seconds=10)
        res3, t3 = vps_semaphore.acquire(vps_id, max_slots=3, hold_seconds=10)
        
        self.assertTrue(res1)
        self.assertTrue(res2)
        self.assertTrue(res3)

        # 4th acquire should fail
        res4, t4 = vps_semaphore.acquire(vps_id, max_slots=3, hold_seconds=10)
        self.assertFalse(res4)
        self.assertIsNone(t4)

        # Count active slots
        self.assertEqual(vps_semaphore.get_active_count(vps_id), 3)

        # Release one slot early
        released = vps_semaphore.release(vps_id, t1)
        self.assertTrue(released)
        self.assertEqual(vps_semaphore.get_active_count(vps_id), 2)

        # Now acquire should succeed again
        res5, t5 = vps_semaphore.acquire(vps_id, max_slots=3, hold_seconds=10)
        self.assertTrue(res5)

        # Cleanup
        r.delete(f"vps:{vps_id}:slot:{t2}")
        r.delete(f"vps:{vps_id}:slot:{t3}")
        r.delete(f"vps:{vps_id}:slot:{t5}")
