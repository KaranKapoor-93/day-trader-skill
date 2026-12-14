"""Tests for the candle-close loop helpers: poc.py (volume profile) and watch.py (bar RVOL).

Offline: every test builds its own bars, nothing is fetched."""

import datetime
import io
import unittest
from contextlib import redirect_stdout

from _load import load

poc = load("trader-timemachine", "poc")
watch = load("trader-timemachine", "watch")


def minute(hm, h, l, v, c=None):
    """One 1-minute bar as poc.py keeps it: (HH:MM, high, low, close, volume)."""
    return (hm, h, l, c if c is not None else (h + l) / 2, v)


class Profile(unittest.TestCase):
    def test_bin_size_scales_with_price(self):
        self.assertEqual(poc.bin_size(50.0), 0.01)
        self.assertEqual(poc.bin_size(700.0), 0.10)
        self.assertEqual(poc.bin_size(4000.0), 0.50)

    def test_volume_is_spread_over_the_bins_a_bar_touched(self):
        prof = poc.profile([minute("10:00", 1.02, 1.00, 300)], 0.01)
        self.assertEqual(sorted(prof), [100, 101, 102])
        for v in prof.values():
            self.assertAlmostEqual(v, 100.0)

    def test_poc_is_the_busiest_bin(self):
        bars = [minute("10:00", 1.00, 1.00, 100), minute("10:01", 1.05, 1.05, 900),
                minute("10:02", 1.10, 1.10, 200)]
        prof = poc.profile(bars, 0.01)
        p, lo, hi = poc.value_area(prof)
        self.assertEqual(p, 105)

    def test_value_area_grows_toward_the_busier_side_until_70_percent(self):
        # bins 100..104 with volumes 10, 20, 50, 15, 5 (total 100): POC 102 holds 50,
        # then 101 (20) brings 70: done
        prof = {100: 10.0, 101: 20.0, 102: 50.0, 103: 15.0, 104: 5.0}
        self.assertEqual(poc.value_area(prof), (102, 101, 102))

    def test_outliers_are_dropped_but_the_open_is_kept(self):
        bars = [minute("09:30", 1, 1, 100000)] + [minute("10:%02d" % i, 1, 1, 100) for i in range(9)]
        bars.append(minute("11:00", 1, 1, 50000))       # 500x the median: a data error
        clean, dropped = poc.drop_outliers(bars)
        self.assertEqual(dropped, 1)
        self.assertIn("09:30", [b[0] for b in clean])
        self.assertNotIn("11:00", [b[0] for b in clean])
        self.assertEqual(poc.drop_outliers([]), ([], 0))

    def test_report_prints_the_poc_and_value_area(self):
        bars = [minute("10:%02d" % i, 700.0 + i * 0.1, 700.0 + i * 0.1, 100) for i in range(10)]
        bars.append(minute("10:30", 700.5, 700.5, 5000 // 6))   # the busiest price, not an outlier
        out = io.StringIO()
        with redirect_stdout(out):
            poc.report("SPY", bars, 700.5)
        text = out.getvalue()
        self.assertIn("POC 700.50", text)
        self.assertIn("value area", text)
        self.assertIn("0 outlier bar(s) dropped", text)


def five(day, hm, v, h=10.0, l=9.0, c=9.5):
    """One 5-minute bar as watch.py keeps it: (date, HH:MM, high, low, close, volume)."""
    return (day, hm, h, l, c, v)


SLOTS = ["09:30", "09:35", "09:40", "09:45", "09:50", "09:55", "10:00", "10:05"]


def history(today_vols, past_vol=100, n_past=20):
    """20 past sessions with `past_vol` a bar, then today with `today_vols` (a list)."""
    rows = []
    start = datetime.date(2026, 9, 1)
    for i in range(n_past):
        day = start + datetime.timedelta(days=i)
        rows += [five(day, t, past_vol) for t in SLOTS]
    today = datetime.date(2026, 10, 19)
    rows += [five(today, t, v) for t, v in zip(SLOTS, today_vols)]
    return rows


class Watch(unittest.TestCase):
    def test_bad_times_flags_a_bar_far_over_the_median(self):
        day = datetime.date(2026, 10, 19)
        bars = [five(day, t, 100) for t in SLOTS]
        bars[5] = five(day, "09:55", 9000)
        self.assertEqual(watch.bad_times(bars), {"09:55"})
        bars[0] = five(day, "09:30", 9000)                # the open is never flagged
        self.assertEqual(watch.bad_times(bars), {"09:55"})
        self.assertEqual(watch.bad_times(bars[:3]), set())  # too few bars to judge

    def test_slot_averages_leave_bad_bars_out(self):
        rows = history([100] * 8)
        rows[3] = rows[3][:5] + (100000,)                  # one bad bar in the oldest session
        avg = watch.slot_averages(rows, datetime.date(2026, 10, 19))
        self.assertEqual(avg["09:45"], 100)

    def test_report_marks_bad_bars_and_the_forming_bar(self):
        rows = history([100, 150, 100, 100, 9000, 120, 80, 50])
        out = io.StringIO()
        with redirect_stdout(out):
            watch.report("SPY", rows, 9.5)
        lines = out.getvalue().splitlines()
        self.assertIn("1 bad bar(s) left out", lines[0])
        self.assertIn("day RVOL 1.08x", lines[0])          # (100+150+100+100+120+80)/600
        self.assertTrue(lines[-1].endswith("forming"))
        self.assertIn("RVOL 0.80x", lines[-2])              # the 10:00 bar: 80 vs 100
        bad = [l for l in lines if "BAD DATA" in l]
        self.assertEqual(len(bad), 1)                       # 09:50 is one of the last 3 shown
        self.assertIn("09:50", bad[0])
        rows = history([100, 100, 100, 100, 100, 100, 9000, 50])
        out = io.StringIO()
        with redirect_stdout(out):
            watch.report("SPY", rows, 9.5)
        self.assertIn("BAD DATA", out.getvalue())


if __name__ == "__main__":
    unittest.main()
