from django.test import SimpleTestCase

from .wake_guard import WakeGuard


class WakeGuardTests(SimpleTestCase):
    def setUp(self):
        self.wall, self.awake = 1_000_000.0, 500.0
        self.guard = WakeGuard(wall=lambda: self.wall, awake=lambda: self.awake)

    def run_awake(self, seconds):
        self.wall += seconds
        self.awake += seconds

    def sleep(self, seconds):
        self.wall += seconds

    def test_starts_ready_and_a_long_step_is_not_mistaken_for_sleep(self):
        self.assertTrue(self.guard.ready())
        self.run_awake(700)
        self.assertTrue(self.guard.ready())

    def test_short_wakes_never_become_ready_until_one_lasts(self):
        for _ in range(3):
            self.sleep(1_000)
            self.assertFalse(self.guard.ready())
            self.run_awake(20)
            self.assertFalse(self.guard.ready())
        self.run_awake(39)
        self.assertFalse(self.guard.ready())
        self.run_awake(1)
        self.assertTrue(self.guard.ready())

    def test_a_small_or_backward_clock_correction_does_not_hold_work(self):
        self.wall += 5
        self.assertTrue(self.guard.ready())
        self.wall -= 3_600
        self.assertTrue(self.guard.ready())
