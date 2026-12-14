"""trader-timemachine's rank_setups.py. No network: a fake runner stands in for
entry.py, exit.py and timemachine.py and answers with made-up JSON."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load

rank = load("trader-timemachine", "rank_setups")


def row(sym, setup, price, stop, too_tight=False):
    """A fresh row as entry.py compare --json writes it."""
    return {"symbol": sym, "setup": setup, "name": setup, "state": "fresh", "trigger_time": "10:15 AM",
            "trigger_price": price, "minutes_since": 2, "stop_ref": stop, "too_tight": too_tight}


def tm_doc(pt, ps, avg, r=2.0):
    """The parts of a timemachine.py run --json result the ranker reads."""
    return {"mc": {"p_target": pt, "p_stop": ps, "p_neither": round(1 - pt - ps, 4), "avg_R": avg,
                   "r_at_target": r},
            "history": {"triggered": 0, "note": "skipped"}, "verdict": "test"}


class FakeRunner(object):
    """Answers each tool by its script name. tm maps a symbol to a timemachine result,
    or to None for a refusal; refuse_plan holds symbols exit.py refuses."""

    def __init__(self, rows, tm, refuse_plan=()):
        self.rows, self.tm, self.refuse_plan, self.calls = rows, tm, set(refuse_plan), []

    def __call__(self, args):
        self.calls.append(list(args))
        script = os.path.basename(args[0])
        if script == "entry.py":
            return 0, json.dumps({"now": "2026-10-19 10:17", "checked": 3, "rows": self.rows}), ""
        sym = args[args.index("--symbol") + 1]
        if script == "exit.py":
            if sym in self.refuse_plan:
                return 1, "", "exit.py: the stop is too tight"
            entry = float(args[args.index("--entry") + 1])
            stop = float(args[args.index("--stop") + 1].split(":")[1])
            setup = args[args.index("--setup") + 1]
            return 0, json.dumps({"symbol": sym, "date": "2026-10-19", "setup": setup, "entry": entry,
                                  "entry_time": "10:15 AM", "stop": stop, "target": round(entry + 2 * (entry - stop), 2),
                                  "risk_per_share": round(entry - stop, 2), "target_r": 2.0,
                                  "flat_by": "15:55", "stop_label": "test"}), ""
        doc = self.tm.get(sym)
        if doc is None:
            return 1, "", "timemachine.py: only 3 full session(s)"
        return 0, json.dumps(doc), ""


def opts(**kw):
    """The argparse namespace with the defaults, as main() would build it."""
    a = rank.argparse.Namespace(universe=None, watchlist=None, symbols=None, add=None, top=10, target="2R",
                                fresh=10, replays=10000, seed=19, until=None, workers=2,
                                config="trader/config.json", date=None, now=None, offline=None,
                                tm_offline=None, write=None, json=False,
                                no_volume=True, min_rvol=None, volume_lookback=20, no_candle=True)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


class Edge(unittest.TestCase):
    def test_edge_is_the_share_over_break_even(self):
        # 40 % target, 40 % stop at 2R: share 50 %, break-even 33.3 %, edge +16.7 points
        e, share, even = rank.edge({"p_target": 0.4, "p_stop": 0.4, "r_at_target": 2.0})
        self.assertAlmostEqual(share, 0.5)
        self.assertAlmostEqual(even, 1 / 3.0)
        self.assertAlmostEqual(e, 0.5 - 1 / 3.0)

    def test_one_r_breaks_even_at_half(self):
        e, share, even = rank.edge({"p_target": 0.3, "p_stop": 0.3, "r_at_target": 1.0})
        self.assertAlmostEqual(e, 0.0)

    def test_no_replay_hit_a_side(self):
        self.assertIsNone(rank.edge({"p_target": 0.0, "p_stop": 0.0, "r_at_target": 2.0}))


class Tickers(unittest.TestCase):
    def test_text_list_with_names_and_extra_symbols(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "list.txt")
        with open(path, "w") as fh:
            fh.write("AAPL|Apple Inc.\nmsft\n# a comment\n\nAAPL\n")
        syms = rank.gather_tickers(opts(universe=path, add="SPY,aapl"))
        self.assertEqual(syms, ["AAPL", "MSFT", "SPY"])

    def test_watchlist_json(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "watchlist.json")
        with open(path, "w") as fh:
            json.dump({"hits": [{"symbol": "tsla"}, {"symbol": "NVDA"}]}, fh)
        self.assertEqual(rank.gather_tickers(opts(watchlist=path)), ["TSLA", "NVDA"])

    def test_symbols_and_add(self):
        self.assertEqual(rank.gather_tickers(opts(symbols="QQQ, IWM", add="SPY")), ["QQQ", "IWM", "SPY"])

    def test_missing_list_is_refused(self):
        with self.assertRaises(rank.RankError):
            rank.gather_tickers(opts(universe="/no/such/file.txt"))


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.rows = [row("AAA", "vwap", 100.0, 99.0), row("BBB", "fvg", 50.0, 49.8),
                     row("CCC", "orb", 20.0, 19.9), row("DDD", "sma", 10.0, 9.99, too_tight=True),
                     row("EEE", "pullback", 30.0, 29.7)]
        self.tm = {"AAA": tm_doc(0.30, 0.60, -0.10),   # share 33.3 %: edge about 0
                   "BBB": tm_doc(0.45, 0.45, 0.35),    # share 50 %: edge +16.7
                   "CCC": tm_doc(0.20, 0.70, -0.35),   # share 22 %: edge -11.1
                   "EEE": None}                        # the time machine refuses it

    def test_ranked_best_edge_first_and_left_out_with_reasons(self):
        fake = FakeRunner(self.rows, self.tm)
        rows, doc = rank.find_signals(["AAA", "BBB", "CCC", "DDD", "EEE"], opts(), fake)
        ranked, left = rank.rank(rows, opts(), fake)
        self.assertEqual([r["symbol"] for r in ranked], ["BBB", "AAA", "CCC"])
        self.assertAlmostEqual(ranked[0]["edge"], 0.1667, places=4)
        reasons = dict((x["symbol"], x["reason"]) for x in left)
        self.assertIn("too tight", reasons["DDD"])
        self.assertIn("only 3 full session", reasons["EEE"])

    def test_plan_uses_the_rows_own_stop_and_target(self):
        fake = FakeRunner(self.rows[:1], self.tm)
        rows, _ = rank.find_signals(["AAA"], opts(target="1.5R"), fake)
        rank.rank(rows, opts(target="1.5R"), fake)
        plan_call = [c for c in fake.calls if os.path.basename(c[0]) == "exit.py"][0]
        self.assertEqual(plan_call[plan_call.index("--stop") + 1], "price:99.0")
        self.assertEqual(plan_call[plan_call.index("--target") + 1], "1.5R")
        tm_call = [c for c in fake.calls if os.path.basename(c[0]) == "timemachine.py"][0]
        self.assertEqual(tm_call[tm_call.index("--until") + 1], "15:55")   # the plan's flat-by
        self.assertEqual(tm_call[tm_call.index("--entry-time") + 1], "10:15 AM")

    def test_compare_gets_one_list_with_every_ticker(self):
        fake = FakeRunner([], {})
        rank.find_signals(["AAA", "SPY"], opts(), fake)
        call = fake.calls[0]
        self.assertIn("--watchlist", call)
        self.assertEqual(call[call.index("--states") + 1], "fresh")

    def test_a_refused_plan_is_left_out(self):
        fake = FakeRunner(self.rows[:2], self.tm, refuse_plan={"AAA"})
        rows, _ = rank.find_signals(["AAA", "BBB"], opts(), fake)
        ranked, left = rank.rank(rows, opts(), fake)
        self.assertEqual([r["symbol"] for r in ranked], ["BBB"])
        self.assertEqual(left[0]["symbol"], "AAA")
        self.assertIn("too tight", left[0]["reason"])

    def test_ties_go_to_the_higher_average_r(self):
        rows = [row("XXX", "vwap", 10.0, 9.9), row("YYY", "vwap", 10.0, 9.9)]
        fake = FakeRunner(rows, {"XXX": tm_doc(0.4, 0.4, 0.10), "YYY": tm_doc(0.4, 0.4, 0.20)})
        ranked, _ = rank.rank(rows, opts(), fake)
        self.assertEqual([r["symbol"] for r in ranked], ["YYY", "XXX"])


def sessions(today_vols, past_vols, date="2026-10-19", n_past=20):
    """{date: {slot: bar}} with only volume set. today_vols / past_vols: {slot: volume}."""
    days = {}
    for i in range(n_past):
        days["2026-09-%02d" % (i + 1)] = dict((s, {"v": v}) for s, v in past_vols.items())
    days[date] = dict((s, {"v": v}) for s, v in today_vols.items())
    return days


class Volume(unittest.TestCase):
    def test_trigger_slot_is_the_bar_that_closed_at_the_trigger_time(self):
        self.assertEqual(rank.trigger_slot("9:35 AM"), 0)     # the 9:30 bar
        self.assertEqual(rank.trigger_slot("10:15 AM"), 8)    # the 10:10 bar
        self.assertEqual(rank.trigger_slot("1:45 PM"), 50)
        self.assertEqual(rank.trigger_slot("13:45"), 50)
        self.assertIsNone(rank.trigger_slot("9:30 AM"))       # no bar closes at the open
        self.assertIsNone(rank.trigger_slot(None))

    def test_bar_and_day_rvol(self):
        # usual: 100 a bar; today: 120, 80, then a 300 trigger bar
        days = sessions({0: 120, 1: 80, 2: 300}, {0: 100, 1: 100, 2: 100})
        v = rank.rvol(days, "2026-10-19", 2)
        self.assertEqual(v["rvol"], 3.0)
        self.assertAlmostEqual(v["day_rvol"], 500 / 300.0, places=2)
        self.assertEqual(v["read"], "confirmed")
        self.assertEqual(v["sessions"], 20)

    def test_lookback_uses_the_latest_sessions_only(self):
        days = sessions({0: 100}, {0: 100})
        days["2026-08-01"] = {0: {"v": 1000000}}   # older than the 5 latest: ignored
        self.assertEqual(rank.rvol(days, "2026-10-19", 0, lookback=5)["rvol"], 1.0)

    def test_reads(self):
        self.assertEqual(rank.volume_read(1.2), "confirmed")
        self.assertEqual(rank.volume_read(1.0), "normal")
        self.assertEqual(rank.volume_read(0.79), "thin")

    def test_bad_slots_flags_a_bar_far_over_the_median(self):
        # nine quiet bars of 100 and one 5,000 bar: the 5,000 bar is a data error
        session = dict((s, {"v": 100}) for s in range(10))
        session[7] = {"v": 5000}
        self.assertEqual(rank.bad_slots(session), {7})
        session[0] = {"v": 5000}                          # the 9:30 bar is never flagged
        self.assertEqual(rank.bad_slots(session), {7})
        self.assertEqual(rank.bad_slots({1: {"v": 100}, 2: {"v": 9000}}), set())  # too few bars

    def test_bad_bars_are_left_out_of_rvol(self):
        quiet = dict((s, 100) for s in range(10))
        spiky = dict(quiet)
        spiky[3] = 10000                                  # a bad bar before the trigger
        v = rank.rvol(sessions(spiky, quiet), "2026-10-19", 8)
        self.assertEqual(v["rvol"], 1.0)
        self.assertAlmostEqual(v["day_rvol"], 800 / 900.0, places=2)
        self.assertEqual(v["dropped"], 1)
        # a bad bar in every past session's baseline is left out too
        v = rank.rvol(sessions(quiet, spiky), "2026-10-19", 3)
        self.assertIsNone(v)                              # no clean baseline for slot 3
        self.assertEqual(rank.rvol(sessions(quiet, spiky), "2026-10-19", 4)["rvol"], 1.0)

    def test_a_bad_trigger_bar_is_not_read(self):
        quiet = dict((s, 100) for s in range(10))
        spiky = dict(quiet)
        spiky[5] = 10000
        days = sessions(spiky, quiet)
        self.assertIsNone(rank.rvol(days, "2026-10-19", 5))
        cache = rank.VolumeCache(opts(), loader=lambda sym, a: days)
        vol, why = cache.check({"symbol": "AAA", "trigger_time": "10:00 AM"}, "2026-10-19")
        self.assertIsNone(vol)
        self.assertIn("data error", why)

    def test_missing_bar_or_baseline(self):
        self.assertIsNone(rank.rvol(sessions({0: 100}, {0: 100}), "2026-10-19", 5))
        self.assertIsNone(rank.rvol({"2026-10-19": {0: {"v": 5}}}, "2026-10-19", 0))

    def rows_and_fake(self):
        rows = [row("AAA", "vwap", 100.0, 99.0), row("BBB", "fvg", 50.0, 49.8)]
        fake = FakeRunner(rows, {"AAA": tm_doc(0.4, 0.4, 0.1), "BBB": tm_doc(0.45, 0.45, 0.35)})
        # 10:15 AM trigger = slot 8: AAA on 1.5x volume, BBB on 0.5x
        vols = {"AAA": sessions({8: 150}, {8: 100}), "BBB": sessions({8: 50}, {8: 100})}
        calls = []

        def loader(sym, a):
            calls.append(sym)
            return vols[sym]
        return rows, fake, loader, calls

    def test_ranked_rows_carry_their_volume(self):
        rows, fake, loader, calls = self.rows_and_fake()
        ranked, left = rank.rank(rows, opts(no_volume=False), fake, loader)
        by = dict((r["symbol"], r) for r in ranked)
        self.assertEqual(by["AAA"]["rvol"], 1.5)
        self.assertEqual(by["AAA"]["volume_read"], "confirmed")
        self.assertEqual(by["BBB"]["volume_read"], "thin")
        self.assertEqual([r["symbol"] for r in ranked], ["BBB", "AAA"])   # still ranked by the edge
        self.assertEqual(left, [])

    def test_min_rvol_leaves_out_thin_triggers_before_the_replay(self):
        rows, fake, loader, calls = self.rows_and_fake()
        ranked, left = rank.rank(rows, opts(no_volume=False, min_rvol=1.2), fake, loader)
        self.assertEqual([r["symbol"] for r in ranked], ["AAA"])
        self.assertIn("thin volume", left[0]["reason"])
        replayed = [c[c.index("--symbol") + 1] for c in fake.calls if os.path.basename(c[0]) == "timemachine.py"]
        self.assertEqual(replayed, ["AAA"])

    def test_one_fetch_a_ticker(self):
        rows = [row("AAA", "vwap", 100.0, 99.0), row("AAA", "orb", 100.0, 99.5)]
        fake = FakeRunner(rows, {"AAA": tm_doc(0.4, 0.4, 0.1)})
        calls = []

        def loader(sym, a):
            calls.append(sym)
            return sessions({8: 100}, {8: 100})
        rank.rank(rows, opts(no_volume=False), fake, loader)
        self.assertEqual(calls, ["AAA"])

    def test_a_failed_fetch_keeps_the_row_without_volume(self):
        rows = [row("AAA", "vwap", 100.0, 99.0)]
        fake = FakeRunner(rows, {"AAA": tm_doc(0.4, 0.4, 0.1)})

        def loader(sym, a):
            raise rank.RankError("could not reach Yahoo")
        ranked, left = rank.rank(rows, opts(no_volume=False), fake, loader)
        self.assertIsNone(ranked[0]["rvol"])
        self.assertIn("could not reach Yahoo", ranked[0]["volume_note"])

    def test_no_volume_never_fetches(self):
        rows, fake, loader, calls = self.rows_and_fake()
        rank.rank(rows, opts(no_volume=True), fake, loader)
        self.assertEqual(calls, [])


def bar(o, h, l, c, v=100):
    """A 5-minute bar with prices and volume."""
    return {"o": o, "h": h, "l": l, "c": c, "v": v}


class Candle(unittest.TestCase):
    """The trigger bar's candle read (candles.py), on its own and in the ranker."""

    def setUp(self):
        self.c = rank.candles_module()

    def test_shapes(self):
        k = lambda b: self.c.shape(b)["kind"]
        self.assertEqual(k(bar(100.0, 101.0, 99.9, 100.95)), "trend_bar")     # big green body
        self.assertEqual(k(bar(100.5, 101.0, 99.0, 100.9)), "hammer")         # long lower wick
        self.assertEqual(k(bar(99.5, 101.0, 99.0, 99.1)), "shooting_star")    # long upper wick
        self.assertEqual(k(bar(100.0, 100.5, 99.55, 100.08)), "doji")
        self.assertEqual(k(bar(100.0, 101.0, 99.9, 99.98)), "gravestone")
        self.assertEqual(k(bar(100.0, 100.1, 99.0, 100.02)), "dragonfly")
        self.assertEqual(k(bar(100.0, 100.6, 99.4, 100.2)), "spinning_top")

    def test_a_doji_with_wicks_both_sides_is_not_a_gravestone(self):
        # upper wick 55 %, lower 35 %: long-legged, not a gravestone
        self.assertEqual(self.c.shape(bar(100.0, 100.6, 99.65, 100.05))["kind"], "long_legged")

    def test_relation_and_engulfing(self):
        prev = bar(101.0, 101.2, 100.0, 100.2)                     # red, real body
        rel = self.c.relation(bar(100.1, 101.5, 99.9, 101.3), prev)
        self.assertIn("outside bar", rel)
        self.assertIn("bullish engulfing", rel)
        self.assertEqual(self.c.relation(bar(100.5, 101.0, 100.2, 100.8), prev), ["inside bar"])

    def test_no_engulfing_against_a_doji(self):
        prev = bar(100.5, 101.0, 100.0, 100.52)                    # doji: no body to engulf
        self.assertNotIn("bullish engulfing", self.c.relation(bar(100.0, 101.5, 99.9, 101.4), prev))

    def test_structure(self):
        up = [bar(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(6)]
        self.assertEqual(self.c.structure(up)[0], "rising")
        down = [bar(100 - i, 100.5 - i, 99 - i, 99.2 - i) for i in range(6)]
        self.assertEqual(self.c.structure(down)[0], "falling")

    def test_read_trigger_fit(self):
        day = {7: bar(100.0, 100.4, 99.8, 100.1), 8: bar(100.1, 101.0, 100.0, 100.95)}
        r = self.c.read_trigger(day, 8)
        self.assertEqual((r["kind"], r["fit"]), ("trend_bar", "strong"))
        day[8] = bar(100.3, 101.0, 100.0, 100.1)                   # closed near the low
        self.assertEqual(self.c.read_trigger(day, 8)["fit"], "weak")
        self.assertIsNone(self.c.read_trigger({8: {"v": 5}}, 8))   # volume only: no read

    def test_ranked_rows_carry_the_candle_from_the_same_fetch(self):
        rows = [row("AAA", "vwap", 100.0, 99.0)]
        fake = FakeRunner(rows, {"AAA": tm_doc(0.4, 0.4, 0.1)})
        days = sessions({8: 150}, {8: 100})
        days["2026-10-19"][7] = bar(100.0, 100.4, 99.8, 100.1, 100)
        days["2026-10-19"][8] = bar(100.1, 101.0, 100.0, 100.95, 150)
        calls = []

        def loader(sym, a):
            calls.append(sym)
            return days
        ranked, left = rank.rank(rows, opts(no_volume=False, no_candle=False), fake, loader)
        self.assertEqual(calls, ["AAA"])                           # one fetch for both reads
        self.assertEqual(ranked[0]["candle"], "trend_bar")
        self.assertEqual(ranked[0]["candle_fit"], "strong")
        self.assertEqual(ranked[0]["rvol"], 1.5)

    def test_candle_without_volume_still_fetches_once(self):
        rows = [row("AAA", "vwap", 100.0, 99.0)]
        fake = FakeRunner(rows, {"AAA": tm_doc(0.4, 0.4, 0.1)})
        calls = []

        def loader(sym, a):
            calls.append(sym)
            return {"2026-10-19": {8: bar(100.3, 101.0, 100.0, 100.1)}}
        ranked, left = rank.rank(rows, opts(no_volume=True, no_candle=False), fake, loader)
        self.assertEqual(calls, ["AAA"])
        self.assertIsNone(ranked[0]["rvol"])
        self.assertEqual(ranked[0]["candle_fit"], "weak")

    def test_report_lists_the_candles_and_weak_ones(self):
        c = self.c.read_trigger({7: bar(100.0, 100.4, 99.8, 100.1), 8: bar(100.3, 101.0, 100.0, 100.1)}, 8)
        r = rank.rank_row(row("AAA", "vwap", 100.0, 99.0),
                          {"entry": 100.0, "stop": 99.0, "target": 102.0, "risk_per_share": 1.0},
                          tm_doc(0.45, 0.45, 0.35), None, None, c, None)
        text = "\n".join(rank.report({"as_of": "2026-10-19 10:17", "tickers": 1, "fresh": 1, "replays": 10000,
                                       "until": "15:55", "ranked": [r], "left_out": [], "fresh_minutes": 10}, 10))
        self.assertIn("Trigger bar candles", text)
        self.assertIn("Weak trigger candle: AAA vwap", text)


class Report(unittest.TestCase):
    def doc(self, ranked):
        return {"as_of": "2026-10-19 10:17", "tickers": 3, "fresh": len(ranked), "replays": 10000,
                "until": "15:55", "ranked": ranked, "left_out": [], "fresh_minutes": 10}

    def test_top_limits_the_rows_and_says_nothing_was_placed(self):
        r = rank.rank_row(row("AAA", "vwap", 100.0, 99.0),
                          {"entry": 100.0, "stop": 99.0, "target": 102.0, "risk_per_share": 1.0},
                          tm_doc(0.45, 0.45, 0.35))
        rows = [dict(r, symbol="S%d" % i) for i in range(12)]
        text = "\n".join(rank.report(self.doc(rows), 10))
        self.assertIn("S9 ", text)
        self.assertNotIn("S10 ", text)
        self.assertIn("Nothing was placed.", text)
        self.assertIn("replays alone", text)       # vwap has no history replay
        self.assertNotIn("%%", text)

    def test_volume_columns_and_thin_note(self):
        r = rank.rank_row(row("AAA", "vwap", 100.0, 99.0),
                          {"entry": 100.0, "stop": 99.0, "target": 102.0, "risk_per_share": 1.0},
                          tm_doc(0.45, 0.45, 0.35),
                          {"rvol": 0.5, "day_rvol": 0.9, "read": "thin"})
        text = "\n".join(rank.report(self.doc([r]), 10))
        self.assertIn("0.50x", text)
        self.assertIn("RVOL = relative volume", text)
        self.assertIn("Thin trigger volume: AAA vwap", text)

    def test_nothing_to_rank(self):
        text = "\n".join(rank.report(self.doc([]), 10))
        self.assertIn("Nothing to rank", text)


class Main(unittest.TestCase):
    def test_bad_top_is_refused(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = rank.main(["--symbols", "SPY", "--top", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--top", err.getvalue())

    def test_min_rvol_with_no_volume_is_refused(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = rank.main(["--symbols", "SPY", "--no-volume", "--min-rvol", "1.2"])
        self.assertEqual(code, 1)
        self.assertIn("--min-rvol", err.getvalue())


if __name__ == "__main__":
    unittest.main()
