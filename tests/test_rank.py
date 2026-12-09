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
                                tm_offline=None, write=None, json=False)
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


if __name__ == "__main__":
    unittest.main()
