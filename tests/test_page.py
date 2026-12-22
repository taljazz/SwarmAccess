"""Reading a slider back after a drag, without Swarm II."""

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "addon" / "appModules"))

from _swarmAccess import model, page  # noqa: E402

BLANK = page.Reading(None, enabled=False)


class SettledReadingTests(unittest.TestCase):
    """After a drag the slider is read until it stops moving."""

    def settle(self, readings):
        """Run _settled_reading against a script of readings on a clock that only sleeping moves."""
        swarm = page.SwarmPage.__new__(page.SwarmPage)
        swarm.rect = lambda setting: model.Rect(0, 0, 37, 537)
        swarm._showing = lambda rect: True
        script = iter(readings)
        last = readings[-1]
        swarm._read_pixels = lambda setting, rect: next(script, last)
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds

        with mock.patch.object(page.time, "sleep", sleep), \
                mock.patch.object(page.time, "monotonic", lambda: clock[0]):
            return swarm._settled_reading(None), clock[0]

    def test_a_thumb_out_of_sight_for_a_moment_is_waited_for(self):
        # The 8 kHz band sent to -9 dB: Swarm II set it, the add-on said "unknown, unavailable".
        reading, _ = self.settle([BLANK] * 8 + [page.Reading(-9.0)])
        self.assertEqual((reading.value, reading.enabled), (-9.0, True))

    def test_a_thumb_that_never_appears_is_reported_and_does_not_hang(self):
        reading, waited = self.settle([BLANK])
        self.assertIsNone(reading.value)
        self.assertLess(waited, 2.0)

    def test_a_moving_thumb_is_read_once_it_stops(self):
        reading, waited = self.settle([page.Reading(v) for v in (10, 20, 28, 30, 30)])
        self.assertEqual(reading.value, 30)
        self.assertLess(waited, 0.5)


if __name__ == "__main__":
    unittest.main()
