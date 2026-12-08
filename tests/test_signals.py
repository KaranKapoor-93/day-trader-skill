"""trader-entry's signal setups (vwap, sma, fvg, pullback) and trader-exit's
setup stop. Every chart here is SYNTHETIC (built in the test, not market data):
five-minute bars from 9:30 ET on Mon 2026-10-19, volume 1,000 a bar."""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load

entry = load("trader-entry", "entry")
exitp = load("trader-exit", "exit")

OPEN_TS = 1792416600       # 2026-10-19 09:30 EDT
PREV_OPEN_TS = OPEN_TS - 3 * 86400   # Fri 2026-10-16 09:30 EDT


def chart(rows, start=OPEN_TS, prev=None, sym="DEMO"):
    """rows: (open, high, low, close) per 5-minute bar from 9:30. prev: rows for the
    session before, which only the sma setup reads."""
    ts, q = [], {"open": [], "high": [], "low": [], "close": [], "volume": []}
    for base, rs in ((PREV_OPEN_TS, prev or []), (start, rows)):
        for i, (o, h, l, c) in enumerate(rs):
            ts.append(base + 300 * i)
            for k, v in zip(("open", "high", "low", "close", "volume"), (o, h, l, c, 1000)):
                q[k].append(v)
    doc = {"chart": {"result": [{"meta": {"symbol": sym, "dataGranularity": "5m",
                                          "regularMarketTime": start + 300 * len(rows)},
                                 "timestamp": ts, "indicators": {"quote": [q]}}]}}
    return entry.parse_chart(json.dumps(doc), sym)


def at_bar(n):
    """The UTC moment the nth bar (0 = the 9:30 bar) has closed, plus a few seconds."""
    return entry.utc_of(OPEN_TS + 300 * (n + 1) + 5)


def bar(c, lo=None, hi=None):
    lo = c - 0.5 if lo is None else lo
    hi = c + 0.5 if hi is None else hi
    return (c, hi, lo, c)


def run(mod, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


VWAP_ROWS = [
    (100.0, 101.0, 99.0, 100.5),   # 9:30 above VWAP 100.17
    (100.5, 100.6, 99.0, 99.2),    # 9:35 under
    (99.2, 99.5, 98.5, 98.8),      # 9:40 under, the dip's low 98.50
    (98.8, 100.5, 98.9, 100.4),    # 9:45 closes back above VWAP: triggers at 9:50
    (100.4, 101.0, 100.0, 100.8),
]


class Vwap(unittest.TestCase):
    def test_reclaim_triggers_with_the_dip_low_as_the_stop(self):
        r = entry.evaluate(chart(VWAP_ROWS), at_bar(4), setup="vwap")
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["time"], "9:50 AM")
        self.assertEqual(r["trigger"]["price"], 100.4)
        self.assertEqual(r["stop_ref"], 98.5)
        self.assertIn("closed back above VWAP", r["trigger"]["detail"])
        self.assertAlmostEqual(r["level"], 99.66, places=2)

    def test_waits_while_under_vwap(self):
        r = entry.evaluate(chart(VWAP_ROWS[:3]), at_bar(2), setup="vwap")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("under VWAP", r["reason"])

    def test_always_above_never_triggers(self):
        rows = [bar(100 + i * 0.5) for i in range(8)]
        r = entry.evaluate(chart(rows), at_bar(7), setup="vwap")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("needs a close under VWAP first", r["reason"])

    def test_a_reclaim_before_the_entry_window_does_not_count(self):
        rows = [(100, 101, 99, 100.5), (100.5, 100.6, 98.8, 99.0), (99.0, 101.0, 99.0, 100.9)]
        cfg = dict(entry.DEFAULTS, no_entries_before="10:00")
        r = entry.evaluate(chart(rows + [bar(101.2)] * 3), at_bar(5), setup="vwap", cfg=cfg)
        self.assertEqual(r["status"], "waiting")      # the 9:40 reclaim closed at 9:45, before 10:00


SMA_CLOSES = [10, 9, 8, 7, 8, 9, 10]


class Sma(unittest.TestCase):
    def test_fast_crosses_above_slow(self):
        rows = [bar(c) for c in SMA_CLOSES]
        r = entry.evaluate(chart(rows), at_bar(6), setup="sma", fast=2, slow=3)
        # slot 5: SMA2 8.5 > SMA3 8.0, after slot 4's SMA2 7.5 <= SMA3 7.67
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["bar_index"], 5)
        self.assertEqual(r["trigger"]["time"], "10:00 AM")
        self.assertEqual(r["stop_ref"], 7.5)          # lowest low of the last 2 bars
        self.assertEqual(r["level"], 8.0)

    def test_warming_up_then_waiting(self):
        r = entry.evaluate(chart([bar(10)]), at_bar(0), setup="sma")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("SMA20 needs 20 closed bars, 1 so far", r["reason"])

    def test_the_previous_session_seeds_the_averages(self):
        prev = [bar(10 - 0.01 * i) for i in range(30)]
        r = entry.evaluate(chart([bar(9.6), bar(9.5)], prev=prev), at_bar(1), setup="sma")
        self.assertEqual(r["setup_params"]["warmup_bars"], 30)
        self.assertNotIn("warming", r["_notes"][0])
        self.assertIn("under SMA20", r["reason"])

    def test_fast_must_be_under_slow(self):
        with self.assertRaises(entry.EntryError):
            entry.evaluate(chart([bar(10)]), at_bar(0), setup="sma", fast=20, slow=9)


FVG_ROWS = [
    (99.5, 100.0, 99.0, 99.8),     # 9:30  bar 1: high 100.00
    (99.8, 101.5, 99.9, 101.3),    # 9:35  the push
    (101.3, 102.0, 100.6, 101.8),  # 9:40  bar 3: low 100.60 > 100.00: gap 100.00 to 100.60
    (101.8, 101.9, 100.3, 100.9),  # 9:45  dips to 100.30, closes 100.90 above the top: triggers at 9:50
]


class Fvg(unittest.TestCase):
    def test_retest_of_the_gap_triggers(self):
        r = entry.evaluate(chart(FVG_ROWS), at_bar(3), setup="fvg")
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["time"], "9:50 AM")
        self.assertEqual(r["stop_ref"], 100.0)
        self.assertEqual(r["level"], 100.6)
        self.assertEqual(r["gap"], {"top": 100.6, "bottom": 100.0, "formed": "9:45 AM"})

    def test_waiting_names_the_open_gap(self):
        r = entry.evaluate(chart(FVG_ROWS[:3]), at_bar(2), setup="fvg")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("$100.00 to $100.60", r["reason"])

    def test_a_low_through_the_bottom_fills_the_gap(self):
        rows = FVG_ROWS[:3] + [(101.8, 101.9, 99.9, 100.9)]
        r = entry.evaluate(chart(rows), at_bar(3), setup="fvg")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("no open bullish fair value gap", r["reason"])

    def test_a_close_inside_the_gap_is_not_a_trigger(self):
        rows = FVG_ROWS[:3] + [(101.8, 101.9, 100.3, 100.5)]
        r = entry.evaluate(chart(rows), at_bar(3), setup="fvg")
        self.assertEqual(r["status"], "waiting")

    def test_small_gaps_are_ignored(self):
        r = entry.evaluate(chart(FVG_ROWS), at_bar(3), setup="fvg", min_gap_pct=1.0)
        self.assertEqual(r["status"], "waiting")


RANGE = [(99.0, 100.0, 98.0, 99.5), (99.5, 99.8, 98.5, 99.0), (99.0, 99.9, 98.6, 99.6)]   # high 100.00


class Pullback(unittest.TestCase):
    def test_breakout_then_pullback_triggers(self):
        rows = RANGE + [(99.6, 100.6, 99.9, 100.5),     # 9:45 breaks out (closes 100.50)
                        (100.5, 101.0, 100.4, 100.8),   # 9:50 holds, low 100.40: no pullback
                        (100.8, 100.9, 100.05, 100.6)]  # 9:55 low 100.05 (within 0.10%), closes above
        r = entry.evaluate(chart(rows), at_bar(5), setup="pullback")
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["time"], "10:00 AM")
        self.assertEqual(r["stop_ref"], 100.0)          # min(low 100.05, level 100.00)
        self.assertIn("after the 9:45 breakout", r["trigger"]["detail"])

    def test_waits_for_the_pullback(self):
        rows = RANGE + [(99.6, 100.6, 99.9, 100.5), (100.5, 101.0, 100.4, 100.8)]
        r = entry.evaluate(chart(rows), at_bar(4), setup="pullback")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("broke out at 9:50 AM", r["reason"])

    def test_a_close_back_under_is_a_failed_breakout(self):
        rows = RANGE + [(99.6, 100.6, 99.9, 100.5),
                        (100.5, 100.6, 99.5, 99.9),     # closes back under 100: failed
                        (99.9, 100.7, 99.95, 100.6)]    # a new breakout, not yet a pullback
        r = entry.evaluate(chart(rows), at_bar(5), setup="pullback")
        self.assertEqual(r["status"], "waiting")
        self.assertIn("failed breakout", r["_notes"][4])
        self.assertIn("broke out at 10:00 AM", r["reason"])
        r = entry.evaluate(chart(rows[:5]), at_bar(4), setup="pullback")
        self.assertIn("the last breakout failed (the 9:50 bar", r["reason"])

    def test_hugging_the_level_is_not_a_pullback(self):
        rows = RANGE + [(99.6, 100.2, 99.9, 100.05),    # 9:45 breaks out, but inside the 0.10% zone
                        (100.05, 100.1, 100.02, 100.08),  # 9:50 still hugging the level: no trigger
                        (100.08, 100.6, 100.05, 100.5),   # 9:55 clears the zone
                        (100.5, 100.5, 100.08, 100.4)]    # 10:00 dips back into it: triggers at 10:05
        r = entry.evaluate(chart(rows), at_bar(6), setup="pullback")
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["bar_index"], 6)
        self.assertEqual(r["trigger"]["time"], "10:05 AM")
        r = entry.evaluate(chart(rows[:5]), at_bar(4), setup="pullback")
        self.assertEqual(r["status"], "waiting")

    def test_your_level_instead_of_the_range(self):
        rows = [bar(101.5), bar(102.5), bar(102.2, lo=101.95)]
        r = entry.evaluate(chart(rows), at_bar(2), setup="pullback", level=102.0,
                           cfg=dict(entry.DEFAULTS, no_entries_before="09:30"))
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["bar_index"], 2)
        self.assertEqual(r["setup_params"]["level_from"], "--level")

    def test_range_still_forming(self):
        r = entry.evaluate(chart(RANGE[:2]), at_bar(1), setup="pullback")
        self.assertEqual(r["phase"], "forming")


class Expiry(unittest.TestCase):
    def test_no_signal_by_the_cutoff_expires(self):
        rows = [bar(100 + i * 0.1) for i in range(78)]          # a steady climb: never under VWAP
        r = entry.evaluate(chart(rows), at_bar(77), setup="vwap")
        self.assertEqual(r["status"], "expired")
        self.assertIn("no VWAP reclaim by 15:30", r["reason"])


class Compare(unittest.TestCase):
    CFG = dict(entry.DEFAULTS)

    def rows(self, rows, n, **kw):
        out = entry.compare_rows(chart(rows), at_bar(n), self.CFG, **kw)
        return {r["setup"]: r for r in out}, out

    def test_the_fresh_signal_ranks_first(self):
        by, out = self.rows(FVG_ROWS, 3)
        self.assertEqual(out[0]["setup"], "fvg")
        self.assertEqual(by["fvg"]["state"], "fresh")
        self.assertEqual(by["fvg"]["risk_now"], 0.9)          # last close 100.90 minus the gap bottom 100.00
        self.assertFalse(by["fvg"]["too_tight"])
        self.assertEqual([r["setup"] for r in out if r["setup"] == "level"], [])   # no --level, no level row

    def test_an_old_trigger_is_stale(self):
        rows = FVG_ROWS + [bar(101.2, lo=100.8)] * 4
        by, _ = self.rows(rows, 7, fresh=10)
        self.assertEqual(by["fvg"]["state"], "stale")
        self.assertEqual(by["fvg"]["minutes_since"], 20)

    def test_trading_through_the_stop_is_broken_even_after_a_recovery(self):
        rows = FVG_ROWS + [(100.9, 101.0, 99.95, 100.2), (100.2, 101.5, 100.1, 101.4)]   # tags 99.95, recovers
        by, out = self.rows(rows, 5)
        self.assertEqual(by["fvg"]["state"], "broken")
        self.assertEqual(by["fvg"]["stopped_at"], "9:55 AM")
        self.assertIsNone(by["fvg"]["risk_now"])
        self.assertNotEqual(out[0]["setup"], "fvg")

    def test_a_level_row_when_given(self):
        by, _ = self.rows(FVG_ROWS, 3, level=103.0)
        self.assertEqual(by["level"]["state"], "waiting")
        self.assertEqual(by["level"]["needs"], "a close above $103.00")
        self.assertAlmostEqual(by["level"]["distance_pct"], 2.04, places=2)

    def test_a_stop_a_hair_under_the_price_is_too_tight(self):
        # a 3-cent gap (100.00 to 100.03), retested with a close at 100.04: 4 cents of risk, 0.04% of the price
        tight = [(100.0, 100.0, 99.0, 99.8), (99.8, 100.2, 99.9, 100.1), (100.1, 100.3, 100.03, 100.2),
                 (100.2, 100.2, 100.02, 100.04)]
        by, out = self.rows(tight, 3, min_gap_pct=0.01)
        self.assertEqual(by["fvg"]["state"], "fresh")
        self.assertEqual(by["fvg"]["risk_now"], 0.04)
        self.assertTrue(by["fvg"]["too_tight"])



class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.tmp)

    def save_chart(self, rows):
        c = chart(rows)
        doc = {"chart": {"result": [{"meta": dict(c["meta"]), "timestamp": [b["t"] for b in c["bars"]],
                                     "indicators": {"quote": [{"open": [b["o"] for b in c["bars"]],
                                                               "high": [b["h"] for b in c["bars"]],
                                                               "low": [b["l"] for b in c["bars"]],
                                                               "close": [b["c"] for b in c["bars"]],
                                                               "volume": [b["v"] for b in c["bars"]]}]}}]}}
        with open("DEMO.json", "w") as fh:
            json.dump(doc, fh)

    def test_fvg_entry_then_exit_uses_the_gap_bottom(self):
        self.save_chart(FVG_ROWS)
        code, out, _ = run(entry, ["check", "DEMO", "--setup", "fvg", "--offline", "DEMO.json",
                                   "--now", "2026-10-19 09:50:05", "--write"])
        self.assertEqual(code, 0, out)
        self.assertIn("Stop reference: $100.00, the bottom of the fair value gap", out)
        with open(os.path.join("trader", "entry.json")) as fh:
            doc = json.load(fh)
        self.assertEqual((doc["setup"], doc["stop_ref"], doc["price"]), ("fvg", 100.0, 100.9))
        code, out, err = run(exitp, ["plan", "--target", "2R", "--now", "2026-10-19 09:51", "--json"])
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual((plan["stop"], plan["stop_rule"], plan["target"]), (100.0, "setup", 102.7))
        self.assertIn("bottom of the fair value gap", plan["stop_label"])

    def test_exit_stop_override_still_works(self):
        self.save_chart(FVG_ROWS)
        run(entry, ["check", "DEMO", "--setup", "fvg", "--offline", "DEMO.json", "--now", "2026-10-19 09:50:05",
                    "--write"])
        code, out, err = run(exitp, ["plan", "--stop", "pct:1", "--now", "2026-10-19 09:51", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["stop_rule"], "pct")

    def test_exit_setup_stop_needs_a_stop_ref(self):
        code, _, err = run(exitp, ["plan", "--symbol", "DEMO", "--entry", "100", "--setup", "vwap",
                                   "--now", "2026-10-19 10:00"])
        self.assertEqual(code, 1)
        self.assertIn("give --stop", err)
        code, _, err = run(exitp, ["plan", "--symbol", "DEMO", "--entry", "100", "--setup", "vwap", "--stop", "setup",
                                   "--now", "2026-10-19 10:00"])
        self.assertEqual(code, 1)
        self.assertIn("stop reference", err)

    def test_level_only_goes_with_level_or_pullback(self):
        self.save_chart(FVG_ROWS)
        code, _, err = run(entry, ["check", "DEMO", "--setup", "vwap", "--level", "100", "--offline", "DEMO.json"])
        self.assertEqual(code, 1)
        self.assertIn("--level is for --setup level or pullback", err)

    def test_compare_prints_a_table_and_writes_the_fresh_signal(self):
        self.save_chart(FVG_ROWS)
        code, out, err = run(entry, ["compare", "DEMO", "--offline", "DEMO.json", "--now", "2026-10-19 09:50:05",
                                     "--write"])
        self.assertEqual(code, 0, err)
        self.assertIn("Freshest signal: fair value gap retest, 9:50 AM at $100.90, stop $100.00", out)
        with open(os.path.join("trader", "entry.json")) as fh:
            self.assertEqual(json.load(fh)["setup"], "fvg")
        code, out, _ = run(entry, ["compare", "DEMO", "--offline", "DEMO.json", "--now", "2026-10-19 09:45:05",
                                   "--json"])
        self.assertEqual(code, 1)
        self.assertIsNone(json.loads(out)["best"])

    def test_compare_over_a_watchlist_keeps_fresh_and_near_waiting(self):
        os.makedirs("charts")
        self.save_chart(FVG_ROWS)
        shutil.move("DEMO.json", os.path.join("charts", "DEMO.json"))
        rows = [bar(c) for c in SMA_CLOSES[:5]]          # SMA9/20 still warming: not near anything
        c = chart(rows, sym="SLOW")
        doc = {"chart": {"result": [{"meta": dict(c["meta"], symbol="SLOW"),
                                     "timestamp": [b["t"] for b in c["bars"]],
                                     "indicators": {"quote": [{k: [b[k[0]] for b in c["bars"]]
                                                               for k in ("open", "high", "low", "close", "volume")}]}}]}}
        with open(os.path.join("charts", "SLOW.json"), "w") as fh:
            json.dump(doc, fh)
        os.makedirs("trader")
        with open(os.path.join("trader", "watchlist.json"), "w") as fh:
            json.dump({"hits": [{"symbol": "DEMO"}, {"symbol": "SLOW"}, {"symbol": "NOPE"}]}, fh)
        code, out, err = run(entry, ["compare", "--watchlist", "--offline", "charts", "--now", "2026-10-19 09:50:05",
                                     "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["checked"], 2)
        self.assertEqual([e["symbol"] for e in doc["errors"]], ["NOPE"])
        self.assertEqual((doc["rows"][0]["symbol"], doc["rows"][0]["setup"], doc["rows"][0]["state"]),
                         ("DEMO", "fvg", "fresh"))
        self.assertTrue(all(r["state"] in ("fresh", "waiting") for r in doc["rows"]))
        self.assertTrue(all(r["distance_pct"] <= 0.5 for r in doc["rows"] if r["state"] == "waiting"))
        code, out, _ = run(entry, ["compare", "--symbols", "DEMO,SLOW", "--offline", "charts",
                                   "--now", "2026-10-19 09:50:05", "--states", "fresh"])
        self.assertIn("DEMO   fvg       fresh", out)
        self.assertIn("1 fresh, 0 waiting", out)
        code, _, err = run(entry, ["compare", "--states", "hot", "--symbols", "DEMO", "--offline", "charts"])
        self.assertIn("--states takes", err)

    def test_watch_replays_a_signal_setup_bar_by_bar(self):
        self.save_chart(VWAP_ROWS)
        code, out, _ = run(entry, ["watch", "DEMO", "--setup", "vwap", "--offline", "DEMO.json",
                                   "--now", "2026-10-19 09:40:05"])
        self.assertEqual(code, 0, out)
        self.assertIn("TRIGGERED: closed back above VWAP", out)
        self.assertTrue(os.path.exists(os.path.join("trader", "entry.json")))


if __name__ == "__main__":
    unittest.main()
