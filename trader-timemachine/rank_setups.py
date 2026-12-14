#!/usr/bin/env python3
"""Setup Ranker for trader-timemachine. Standard library only. Long side only.
It never places an order.

Finds every fresh entry signal on a list of tickers, plans each one, replays
each plan in the Time Machine and lists the best ones first:

    python3 rank_setups.py --universe trader/sp500_tickers.txt --add SPY
    python3 rank_setups.py --universe trader/sp500_tickers.txt --add SPY --top 10 --write
    python3 rank_setups.py --symbols SPY,QQQ,TSLA,NVDA
    python3 rank_setups.py --watchlist                      # the scanner's trader/watchlist.json

The steps, each one the pack's own tool (run as a separate process, so
the numbers are the same as running the tools by hand):

  1. Signals.  entry.py compare --states fresh --json: orb, vwap, sma, fvg and
               pullback on every ticker. A fresh row triggered in the last
               --fresh minutes (10) and has not traded down to its stop since.
               Rows marked TOO TIGHT are dropped (trader-exit refuses them).
  2. Plans.    exit.py plan --json for each fresh row: the row's own stop
               (stop_ref, rounded down to the cent) and a --target R multiple
               (2R by default). A plan trader-exit refuses is left out, with
               its reason.
  3. Replays.  timemachine.py run --json for each plan, --replays sessions
               (10,000) to --until (the plan's flat-by time, 15:55).
  4. Volume.   The trigger bar's RVOL (relative volume): its volume over the
               average volume of the same 5-minute slot in the last
               --volume-lookback sessions (20), plus the day so far against
               the same stretch of those sessions. 1.2x or more reads
               "confirmed", under 0.8x "thin". It is shown, not ranked on;
               --min-rvol X leaves out rows whose trigger bar is under X.
               Uses the Time Machine's own Yahoo fetch (one request a ticker).
               --no-volume skips it.
     Candle.   From the same fetch, the trigger bar's candle (candles.py):
               its shape (trend bar, hammer, doji, shooting star ...), body
               and wicks, where it closed in its range, how it sits against
               the bar before (inside, outside, engulfing) and the structure
               of the last 6 bars. "strong" when it leans bullish and closed
               in the top third, "weak" when it leans bearish or closed in the
               bottom third. Shown, not ranked on. --no-candle skips it.
  5. Ranking.  By the edge, best first: the target's share of the replays that
               hit one side, target / (target + stop), minus the share that
               breaks even at the plan's R, 1 / (1 + R) (33 % at 2R). A
               positive edge means the target came first more often than the
               plan needs to break even. Ties go to the higher average R.

Writes trader/ranked.json with --write: every ranked row, the left-out rows
and why, and the time of the run.

Limits, said in the output too: the Time Machine's history replay knows the
opening-range breakout only, so vwap, sma, fvg and pullback rank on the
10,000 replays alone. A replay built from 60 days of the stock's own bars is
not a prediction. A full S&P 500 run takes about 10 minutes, and "fresh" lasts
10 minutes: re-check a ranked row with entry.py compare TICKER before acting.

Exit codes: 0 = at least one ranked row, 1 = nothing to rank or an error.
"""

import argparse
import concurrent.futures
import datetime
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ENTRY = os.path.join(ROOT, "trader-entry", "entry.py")
EXIT = os.path.join(ROOT, "trader-exit", "exit.py")
TM = os.path.join(HERE, "timemachine.py")
CANDLES = os.path.join(HERE, "candles.py")
VOLUME_LOOKBACK = 20   # past sessions in the volume baseline
CONFIRMED = 1.2        # trigger bar RVOL at or above this reads "confirmed"
THIN = 0.8             # under this reads "thin"
BAD_X = 10             # a bar over this multiple of its session's median bar is a data error
BAD_MIN_BARS = 6       # need at least this many bars in a session to judge a median
NOTE = ("A replay built from the stock's own last 60 days is not a prediction, and a rank is not a "
        "recommendation. Nothing was placed.")


class RankError(Exception):
    pass


# ---------------------------------------------------------------- running the pack's tools

def run_tool(args, timeout=900):
    """Run one of the pack's scripts with this Python. Returns (exit code, stdout, stderr)."""
    p = subprocess.run([sys.executable] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def last_line(text):
    """The last non-empty line of a tool's error output: its one-line reason."""
    lines = [s.strip() for s in (text or "").splitlines() if s.strip()]
    return lines[-1] if lines else "no output"


def parse_json(out, what):
    try:
        return json.loads(out)
    except ValueError:
        raise RankError("%s did not return JSON" % what)


# ---------------------------------------------------------------- step 1: the tickers and the signals

def read_tickers(path):
    """A text list of tickers (one a line, SYMBOL or SYMBOL|Name) or a watchlist.json (hits[].symbol)."""
    if not os.path.exists(path):
        raise RankError("no ticker list at %s" % path)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if path.endswith(".json"):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise RankError("%s is not valid JSON: %s" % (path, e))
        return [str(h.get("symbol") or "").upper() for h in doc.get("hits") or [] if h.get("symbol")]
    out = []
    for line in text.splitlines():
        sym = line.split("|")[0].strip().upper()
        if sym and not sym.startswith("#"):
            out.append(sym)
    return out


def gather_tickers(a):
    """The tickers to scan, in order, with no repeats: --symbols, or the list file, plus --add."""
    syms = []
    if a.symbols:
        syms += [s.strip().upper() for s in a.symbols.replace(" ", ",").split(",") if s.strip()]
    else:
        syms += read_tickers(a.universe or a.watchlist or "trader/watchlist.json")
    if a.add:
        syms += [s.strip().upper() for s in a.add.split(",") if s.strip()]
    seen, out = set(), []
    for s in syms:
        if s not in seen:
            seen.add(s)
            out.append(s)
    if not out:
        raise RankError("no tickers to scan")
    return out


def find_signals(syms, a, runner=run_tool):
    """Step 1: entry.py compare over the tickers, fresh rows only. Returns (rows, compare doc)."""
    fd, path = tempfile.mkstemp(prefix="rank_tickers_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(syms) + "\n")
        args = [ENTRY, "compare", "--watchlist", path, "--states", "fresh", "--fresh", str(a.fresh), "--json"]
        if a.now:
            args += ["--now", a.now]
        if a.offline:
            args += ["--offline", a.offline]
        code, out, err = runner(args)
    finally:
        os.remove(path)
    if not out.strip():
        raise RankError("entry.py compare: %s" % last_line(err))
    doc = parse_json(out, "entry.py compare")
    rows = [r for r in doc.get("rows") or [] if r.get("state") == "fresh"]
    return rows, doc


# ---------------------------------------------------------------- step 2: a plan for each signal

def plan_signal(row, a, runner=run_tool):
    """Step 2: exit.py plan for one fresh row. Returns (plan, None) or (None, reason)."""
    if row.get("too_tight"):
        return None, "stop too tight: under 0.05% of the price"
    if row.get("stop_ref") is None or row.get("trigger_price") is None:
        return None, "the row has no entry price or stop"
    args = [EXIT, "plan", "--symbol", row["symbol"], "--entry", str(row["trigger_price"]),
            "--setup", row["setup"],
            "--stop", "price:%s" % row["stop_ref"], "--target", a.target, "--json",
            "--config", a.config]
    if row.get("trigger_time"):
        args += ["--time", row["trigger_time"]]
    if a.date:
        args += ["--date", a.date]
    if a.now:
        args += ["--now", a.now]
    code, out, err = runner(args)
    if code != 0 or not out.strip():
        return None, "exit.py: %s" % last_line(err).replace("exit.py: ", "")
    return parse_json(out, "exit.py plan"), None


# ---------------------------------------------------------------- step 3: the Time Machine

def replay_plan(plan, a, runner=run_tool):
    """Step 3: timemachine.py run for one plan. Returns (result, None) or (None, reason)."""
    args = [TM, "run", "--symbol", plan["symbol"], "--date", plan["date"],
            "--entry", str(plan["entry"]), "--stop", str(plan["stop"]), "--target", str(plan["target"]),
            "--setup", plan["setup"], "--replays", str(a.replays), "--seed", str(a.seed),
            "--until", a.until or plan.get("flat_by") or "15:55", "--json"]
    if plan.get("entry_time"):
        args += ["--entry-time", plan["entry_time"]]
    if a.now:
        args += ["--now", a.now]
    if a.tm_offline:
        args += ["--offline", a.tm_offline]
    code, out, err = runner(args)
    if code != 0 or not out.strip():
        return None, "timemachine.py: %s" % last_line(err).replace("timemachine.py: ", "")
    return parse_json(out, "timemachine.py run"), None


# ---------------------------------------------------------------- step 4: volume

_TM_MODULE = None


def tm_module():
    """timemachine.py loaded as a module, once, for its Yahoo fetch and bar parsing."""
    global _TM_MODULE
    if _TM_MODULE is None:
        spec = importlib.util.spec_from_file_location("trader_timemachine_for_rank", TM)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TM_MODULE = mod
    return _TM_MODULE


_CANDLES_MODULE = None


def candles_module():
    """candles.py loaded as a module, once, for the trigger bar's candle read."""
    global _CANDLES_MODULE
    if _CANDLES_MODULE is None:
        spec = importlib.util.spec_from_file_location("trader_candles_for_rank", CANDLES)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CANDLES_MODULE = mod
    return _CANDLES_MODULE


def load_sessions(sym, a):
    """{date: {slot: bar}} of completed regular-session 5-minute bars, 60 days, from the
    Time Machine's own fetch (or --tm-offline). Each bar carries its volume as "v"."""
    tm = tm_module()
    try:
        text = tm.read_offline(a.tm_offline, sym) if a.tm_offline else tm.fetch_chart(sym)
        result = tm.chart_result(text, sym)
        _, bars, _ = tm.parse_bars(result, tm.parse_now(a.now))
    except tm.TMError as e:
        raise RankError(str(e))
    return tm.split_sessions(bars)


def trigger_slot(trigger_time):
    """The 5-minute slot (0 = the 9:30 bar) of the bar that closed at a trigger time
    like "10:15 AM". entry.py stamps a trigger with the bar's close, so the bar
    started 5 minutes earlier. None when the time can't be read."""
    try:
        t = datetime.datetime.strptime((trigger_time or "").strip().upper(), "%I:%M %p")
    except ValueError:
        try:
            t = datetime.datetime.strptime((trigger_time or "").strip(), "%H:%M")
        except ValueError:
            return None
    start = t.hour * 60 + t.minute - 5 - (9 * 60 + 30)
    return start // 5 if start >= 0 else None


def bad_slots(session, x=BAD_X):
    """Slots whose volume is a data error: over `x` times the session's median bar.

    Yahoo's free 5-minute bars sometimes carry a volume 10x to 100x too big (a 139M-share
    5-minute NVDA bar, a 2M-share SPY bar between 0.3M neighbours). Left in, one such bar
    makes a quiet trigger read "confirmed" and inflates the day's RVOL to 3x or more.
    The 9:30 bar (slot 0) is busy by nature and is never flagged. Returns a set of slots."""
    vols = sorted(b["v"] for s, b in session.items() if s != 0 and b.get("v"))
    if len(vols) < BAD_MIN_BARS:
        return set()
    mid = len(vols) // 2
    med = vols[mid] if len(vols) % 2 else (vols[mid - 1] + vols[mid]) / 2.0
    if med <= 0:
        return set()
    return {s for s, b in session.items() if s != 0 and b.get("v", 0) > x * med}


def rvol(days, date, slot, lookback=VOLUME_LOOKBACK):
    """Relative volume of one bar, from {date: {slot: bar}}.

    bar_rvol: the bar's volume / the average volume of the same slot over the last
              `lookback` sessions before `date` that have that slot.
    day_rvol: the day's volume up to and including that bar / the same sessions'
              average volume over the same slots.
    Bad bars (see bad_slots) are left out of the baseline and of both day sums; the
    count left out is returned as "dropped". A bad trigger bar itself returns None.
    Returns a dict, or None when the bar or the baseline is missing."""
    today = days.get(date) or {}
    bar = today.get(slot)
    bad_today = bad_slots(today)
    if bar is None or slot in bad_today:
        return None
    past = [d for d in sorted(days) if d < date][-lookback:]
    bad = {d: bad_slots(days[d]) for d in past}
    same = [days[d][slot]["v"] for d in past if slot in days[d] and slot not in bad[d]]
    if not same or sum(same) <= 0:
        return None
    avg = float(sum(same)) / len(same)
    # The day so far: slots 0..slot, summed today and averaged across the past sessions
    cum_today = sum(b["v"] for s, b in today.items() if s <= slot and s not in bad_today)
    cum_past = [sum(b["v"] for s, b in days[d].items() if s <= slot and s not in bad[d])
                for d in past]
    dropped = sum(1 for s in bad_today if s <= slot) + sum(
        1 for d in past for s in bad[d] if s <= slot)
    cum_avg = float(sum(cum_past)) / len(cum_past) if cum_past else 0.0
    bar_x = bar["v"] / avg
    return {"bar_volume": int(bar["v"]), "slot_avg": int(round(avg)), "rvol": round(bar_x, 2),
            "day_rvol": round(cum_today / cum_avg, 2) if cum_avg > 0 else None,
            "sessions": len(same), "dropped": dropped, "read": volume_read(bar_x)}


def volume_read(x):
    """One word for a trigger bar's RVOL."""
    if x is None:
        return None
    if x >= CONFIRMED:
        return "confirmed"
    if x < THIN:
        return "thin"
    return "normal"


class VolumeCache(object):
    """One fetch a ticker, shared across its setups and the worker threads."""

    def __init__(self, a, loader=load_sessions):
        self.a, self.loader, self.lock, self.data = a, loader, threading.Lock(), {}

    def days(self, sym):
        with self.lock:
            if sym not in self.data:
                try:
                    self.data[sym] = (self.loader(sym, self.a), None)
                except RankError as e:
                    self.data[sym] = (None, str(e))
            return self.data[sym]

    def check(self, row, date):
        """(volume dict, None) or (None, reason)."""
        slot = trigger_slot(row.get("trigger_time"))
        if slot is None:
            return None, "no trigger time to read the volume at"
        days, err = self.days(row["symbol"])
        if days is None:
            return None, err
        if slot in bad_slots(days.get(date) or {}):
            return None, ("the trigger bar's volume looks like a data error (over %dx the "
                          "session's median bar), so its RVOL was not read" % BAD_X)
        v = rvol(days, date, slot, getattr(self.a, "volume_lookback", VOLUME_LOOKBACK))
        if v is None:
            return None, "no volume for the trigger bar or its baseline"
        return v, None

    def check_candle(self, row, date):
        """(candle dict, None) or (None, reason): the trigger bar's candle, read from the
        same cached sessions as the volume (no second fetch)."""
        slot = trigger_slot(row.get("trigger_time"))
        if slot is None:
            return None, "no trigger time to read the candle at"
        days, err = self.days(row["symbol"])
        if days is None:
            return None, err
        c = candles_module().read_trigger(days.get(date) or {}, slot)
        if c is None:
            return None, "no prices for the trigger bar"
        return c, None


# ---------------------------------------------------------------- step 5: the ranking

def edge(mc):
    """(edge, share, break_even), the Time Machine's own lean() measure, or None when no
    replay hit the target or the stop."""
    pt, ps = mc.get("p_target", 0.0), mc.get("p_stop", 0.0)
    if pt + ps <= 0:
        return None
    r = mc.get("r_at_target") or 1.0
    share, even = pt / (pt + ps), 1.0 / (1.0 + r)
    return share - even, share, even


def rank_row(row, plan, tm, volume=None, volume_note=None, candle=None, candle_note=None):
    """One ranked row: the signal, its plan, its Time Machine numbers, its volume and
    its trigger bar's candle."""
    mc = tm.get("mc") or {}
    e = edge(mc)
    hist = tm.get("history") or {}
    return {
        "symbol": row["symbol"], "setup": row["setup"], "name": row.get("name") or row["setup"],
        "trigger_time": row.get("trigger_time"), "minutes_since": row.get("minutes_since"),
        "entry": plan["entry"], "stop": plan["stop"], "target": plan["target"],
        "risk_per_share": plan["risk_per_share"], "risk_pct": round(100.0 * plan["risk_per_share"] / plan["entry"], 2),
        "stop_label": plan.get("stop_label"), "target_r": plan.get("target_r"),
        "p_target": mc.get("p_target"), "p_stop": mc.get("p_stop"), "p_neither": mc.get("p_neither"),
        "avg_R": mc.get("avg_R"),
        "edge": None if e is None else round(e[0], 4),
        "share": None if e is None else round(e[1], 4),
        "break_even": None if e is None else round(e[2], 4),
        "history_trades": hist.get("triggered"),
        "history_note": hist.get("note"),
        "verdict": tm.get("verdict"),
        "rvol": (volume or {}).get("rvol"),
        "day_rvol": (volume or {}).get("day_rvol"),
        "volume_read": (volume or {}).get("read"),
        "volume": volume,
        "volume_note": volume_note,
        "candle": (candle or {}).get("kind"),
        "candle_fit": (candle or {}).get("fit"),
        "candle_read": candle,
        "candle_note": candle_note,
    }


def sort_key(r):
    """Best first: the higher edge, then the higher average R. No edge sorts last."""
    e = r["edge"] if r["edge"] is not None else -9.0
    avg = r["avg_R"] if r["avg_R"] is not None else -9.0
    return (-e, -avg, r["symbol"], r["setup"])


def rank(rows, a, runner=run_tool, loader=load_sessions):
    """Steps 2 to 5 for every fresh row. Returns (ranked, left_out)."""
    ranked, left_out = [], []
    use_volume = not getattr(a, "no_volume", False)
    min_rvol = getattr(a, "min_rvol", None)
    use_candle = not getattr(a, "no_candle", False)
    # One fetch a ticker serves both the volume and the candle read
    cache = VolumeCache(a, loader) if (use_volume or use_candle) else None
    plans = []
    for row in rows:
        plan, why = plan_signal(row, a, runner)
        if plan is None:
            left_out.append({"symbol": row["symbol"], "setup": row["setup"], "reason": why})
        else:
            plans.append((row, plan))

    def one(item):
        row, plan = item
        vol, vol_why = (None, None)
        bar, bar_why = (None, None)
        if use_candle:
            bar, bar_why = cache.check_candle(row, plan["date"])
        if use_volume:
            vol, vol_why = cache.check(row, plan["date"])
            # --min-rvol: a thin trigger bar is left out before its replay
            if min_rvol is not None and (vol is None or vol["rvol"] < min_rvol):
                why = ("thin volume: trigger bar %.2fx the usual, under --min-rvol %.2fx" % (vol["rvol"], min_rvol)
                       if vol else "volume unknown (%s), and --min-rvol is set" % vol_why)
                return row, plan, None, why, vol, vol_why, bar, bar_why
        tm, why = replay_plan(plan, a, runner)
        return row, plan, tm, why, vol, vol_why, bar, bar_why

    # The replays fetch 60 days of bars each, so run a few at a time.
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        for row, plan, tm, why, vol, vol_why, bar, bar_why in pool.map(one, plans):
            if tm is None:
                left_out.append({"symbol": row["symbol"], "setup": row["setup"], "reason": why})
            else:
                ranked.append(rank_row(row, plan, tm, vol, vol_why, bar, bar_why))
    ranked.sort(key=sort_key)
    return ranked, left_out


# ---------------------------------------------------------------- output

def pct(x):
    return "-" if x is None else "%.1f%%" % (100.0 * x)


def times(x):
    """A volume multiple like 1.35x, or - when unknown."""
    return "-" if x is None else "%.2fx" % x


def report(doc, top):
    lines = []
    lines.append("Setup ranking, %s ET: %d tickers, %d fresh signals, %d planned and replayed (%s replays, to %s)."
                 % (doc["as_of"], doc["tickers"], doc["fresh"], len(doc["ranked"]), "{:,}".format(doc["replays"]),
                    doc["until"]))
    if not doc["ranked"]:
        lines.append("Nothing to rank: no fresh signal made it through the plan and the replays.")
    else:
        lines.append("")
        lines.append("%-3s %-6s %-9s %-8s %9s %9s %9s %6s %7s %7s %7s %7s %6s %6s %6s" % (
            "#", "TICKER", "SETUP", "TRIGGER", "ENTRY", "STOP", "TARGET", "RISK", "TARGET", "STOP", "NEITHER",
            "EDGE", "AVG R", "RVOL", "DAY"))
        lines.append("%-3s %-6s %-9s %-8s %9s %9s %9s %6s %7s %7s %7s %7s %6s %6s %6s" % (
            "", "", "", "", "", "", "", "", "FIRST", "FIRST", "", "", "", "BAR", "RVOL"))
        for i, r in enumerate(doc["ranked"][:top], 1):
            lines.append("%-3d %-6s %-9s %-8s %9.2f %9.2f %9.2f %5.2f%% %7s %7s %7s %+6.1f %+6.2f %6s %6s" % (
                i, r["symbol"], r["setup"], r["trigger_time"] or "-", r["entry"], r["stop"], r["target"],
                r["risk_pct"], pct(r["p_target"]), pct(r["p_stop"]), pct(r["p_neither"]),
                100.0 * (r["edge"] or 0.0), r["avg_R"] or 0.0, times(r.get("rvol")), times(r.get("day_rvol"))))
        lines.append("")
        lines.append("EDGE = the target's share of the replays that hit one side, minus the share that breaks "
                     "even at the plan's R (33.3% at 2R), in percentage points. Positive: the target came first "
                     "more often than the plan needs.")
        if any(r.get("rvol") is not None for r in doc["ranked"][:top]):
            lines.append("RVOL = relative volume: the trigger bar's volume over the same 5-minute slot's average "
                         "in the last %d sessions; DAY RVOL = the day so far against the same stretch. "
                         "%.1fx or more confirms the move, under %.1fx is a thin trigger."
                         % (doc.get("volume_lookback") or VOLUME_LOOKBACK, CONFIRMED, THIN))
            thin = ["%s %s" % (r["symbol"], r["setup"]) for r in doc["ranked"][:top] if r.get("volume_read") == "thin"]
            if thin:
                lines.append("Thin trigger volume: %s. The breakout had less volume behind it than usual "
                             "for that time of day." % ", ".join(thin))
        read = [r for r in doc["ranked"][:top] if r.get("candle_read")]
        if read:
            lines.append("")
            lines.append("Trigger bar candles (price action, shown, not ranked on):")
            for r in read:
                c = r["candle_read"]
                rel = ", ".join(c.get("relation") or [])
                lines.append("  %s %s %s: %s. %s%s. Fit for a long: %s. Structure: %s." % (
                    r["symbol"], r["setup"], r["trigger_time"] or "-", c["name"], c["traits"],
                    "; " + rel if rel else "", c["fit"], c["structure_note"]))
            weak = ["%s %s" % (r["symbol"], r["setup"]) for r in read if r.get("candle_fit") == "weak"]
            if weak:
                lines.append("Weak trigger candle: %s. The trigger bar leaned bearish or closed in the bottom "
                             "third of its range." % ", ".join(weak))
            lines.append("")
        many = [r["symbol"] for r in doc["ranked"][:top] if (r["p_neither"] or 0) > 0.4]
        if many:
            lines.append("Most replays hit neither side for %s: the edge rests on few replays there, and the "
                         "price at the flat-by decides the rest." % ", ".join(many))
        no_hist = sum(1 for r in doc["ranked"][:top] if r["setup"] != "orb")
        if no_hist:
            lines.append("%d of these rank on the %s replays alone: the history replay knows the "
                         "opening-range breakout (orb) only." % (no_hist, "{:,}".format(doc["replays"])))
    if doc["left_out"]:
        lines.append("Left out %d: %s." % (len(doc["left_out"]), "; ".join(
            "%s %s (%s)" % (x["symbol"], x["setup"], x["reason"]) for x in doc["left_out"][:8])
            + ("; ..." if len(doc["left_out"]) > 8 else "")))
    lines.append("Fresh lasts %d minutes: re-check a row with entry.py compare TICKER before acting." % doc["fresh_minutes"])
    lines.append(NOTE)
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="Rank fresh entry signals by the Time Machine (trader-timemachine).")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--universe", metavar="PATH", help="a text list of tickers (SYMBOL or SYMBOL|Name a line)")
    g.add_argument("--watchlist", nargs="?", const="trader/watchlist.json", metavar="PATH",
                   help="a watchlist.json from the scanner (the default list)")
    g.add_argument("--symbols", help="comma-separated tickers")
    ap.add_argument("--add", help="more tickers on top of the list, e.g. SPY or SPY,QQQ")
    ap.add_argument("--top", type=int, default=10, help="rows to print (default 10)")
    ap.add_argument("--target", default="2R", help="the plan's target: 2R (default), 1R, 1.5R ...")
    ap.add_argument("--fresh", type=int, default=10, help="minutes a signal stays fresh (default 10)")
    ap.add_argument("--replays", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=19)
    ap.add_argument("--until", help="end each replay at this time (default: the plan's flat-by, 15:55)")
    ap.add_argument("--workers", type=int, default=4, help="Time Machine runs at a time (default 4)")
    ap.add_argument("--min-rvol", type=float, metavar="X",
                    help="leave out rows whose trigger bar's relative volume is under X, e.g. 1.2")
    ap.add_argument("--volume-lookback", type=int, default=VOLUME_LOOKBACK,
                    help="past sessions in the volume baseline (default %d)" % VOLUME_LOOKBACK)
    ap.add_argument("--no-volume", action="store_true", help="skip the volume check")
    ap.add_argument("--no-candle", action="store_true", help="skip the trigger bar's candle read")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--date", help="session date YYYY-MM-DD (default today)")
    ap.add_argument("--now", help='pretend it is this New York time, e.g. "2026-10-19 10:15"')
    ap.add_argument("--offline", metavar="PATH", help="entry.py: saved charts (a folder of <TICKER>.json)")
    ap.add_argument("--tm-offline", metavar="FILE", help="timemachine.py: a saved 60-day chart JSON")
    ap.add_argument("--write", nargs="?", const="trader/ranked.json", metavar="PATH",
                    help="save every row (default trader/ranked.json)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.top < 1:
            raise RankError("--top must be at least 1")
        if a.volume_lookback < 1:
            raise RankError("--volume-lookback must be at least 1")
        if a.no_volume and a.min_rvol is not None:
            raise RankError("--min-rvol needs the volume check: drop --no-volume")
        syms = gather_tickers(a)
        print("Step 1 of 3: every setup on %d tickers (one Yahoo request each)..." % len(syms), file=sys.stderr)
        rows, cmp_doc = find_signals(syms, a)
        print("Steps 2-3 of 3: planning, volume, candles and replaying %d fresh signals..." % len(rows), file=sys.stderr)
        ranked, left_out = rank(rows, a)
        doc = {"created_by": "trader-timemachine rank_setups",
               "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "as_of": cmp_doc.get("now"), "tickers": len(syms), "checked": cmp_doc.get("checked"),
               "fresh": len(rows), "fresh_minutes": a.fresh, "replays": a.replays,
               "until": a.until or "the flat-by (15:55)", "target": a.target,
               "volume_lookback": None if a.no_volume else a.volume_lookback, "min_rvol": a.min_rvol,
               "ranked": ranked, "left_out": left_out, "errors": cmp_doc.get("errors") or [], "note": NOTE}
        if a.write:
            d = os.path.dirname(a.write)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(a.write, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2)
                fh.write("\n")
        if a.json:
            print(json.dumps(doc, indent=2))
        else:
            print("\n".join(report(doc, a.top)))
            if a.write:
                print("Wrote %s." % a.write)
        return 0 if ranked else 1
    except (RankError, subprocess.TimeoutExpired) as e:
        print("rank_setups.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
