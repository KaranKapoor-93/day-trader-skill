#!/usr/bin/env python3
"""Candle reader for trader-timemachine. Standard library only.

Describes 5-minute candles by their price action alone: the candle's shape
(doji, hammer, shooting star, trend bar, spinning top ...), its traits (range
against the day's average bar, body and wick sizes, where it closed in its
range), how it relates to the bar before it (inside, outside, engulfing,
higher or lower high and low) and the swing structure over the last few bars.

A bar is a dict with "o", "h", "l", "c" (and anything else). It describes;
it is not a signal on its own. rank_setups.py uses it to read each trigger bar:

    python3 candles.py SPY            # today's last 3 completed bars, from Yahoo
"""

import sys

DOJI_BODY = 0.10      # body at or under 10 % of the range: a doji
SMALL_BODY = 0.30     # at or under 30 %: a spinning top
BIG_BODY = 0.70       # at or over 70 %: a trend bar (marubozu-style)
SHORT_WICK = 0.15     # the opposite wick of a hammer, star, dragonfly or gravestone
ENGULF_MIN = 0.20     # the previous body must be at least 20 % of its range to be engulfed
EPS = 1e-9


def has_ohlc(b):
    """True when a bar carries all four prices."""
    return b is not None and all(b.get(k) is not None for k in ("o", "h", "l", "c"))


def color(b):
    """green (closed above its open), red (below) or flat."""
    return "green" if b["c"] > b["o"] else "red" if b["c"] < b["o"] else "flat"


def parts(b):
    """(range, body share, upper wick share, lower wick share, close location), each
    share of the bar's range. Close location: 0 = closed on the low, 1 = on the high."""
    rng = (b["h"] - b["l"]) or EPS
    body = abs(b["c"] - b["o"])
    upper = b["h"] - max(b["o"], b["c"])
    lower = min(b["o"], b["c"]) - b["l"]
    return rng, body / rng, upper / rng, lower / rng, (b["c"] - b["l"]) / rng


def shape(b, avg_range=None):
    """Name one candle and measure it. Returns a dict:
    kind (a short key), name (plain words), lean (bullish, bearish or neutral),
    range, size (range over avg_range), body, upper, lower, close_loc, third, color."""
    rng, body, up, lo, loc = parts(b)
    col = color(b)
    # The single-candle definitions, tested in this order
    if body <= DOJI_BODY:
        if lo >= 0.6 and up <= SHORT_WICK:
            kind, name, lean = "dragonfly", "dragonfly doji (long lower wick: sellers rejected)", "bullish"
        elif up >= 0.6 and lo <= SHORT_WICK:
            kind, name, lean = "gravestone", "gravestone doji (long upper wick: buyers rejected)", "bearish"
        elif up >= 0.5:
            kind, name, lean = "long_legged", "long-legged doji, upper wick longer (rejected from the high)", "bearish"
        elif lo >= 0.5:
            kind, name, lean = "long_legged", "long-legged doji, lower wick longer (rejected from the low)", "bullish"
        else:
            kind, name, lean = "doji", "doji (indecision)", "neutral"
    elif lo >= 2 * body and up <= SHORT_WICK:
        kind, name, lean = "hammer", "hammer / pin bar up (lower wick 2x the body: buyers stepped in)", "bullish"
    elif up >= 2 * body and lo <= SHORT_WICK:
        kind, name, lean = "shooting_star", "shooting star / pin bar down (upper wick 2x the body: sellers stepped in)", "bearish"
    elif body >= BIG_BODY:
        kind = "trend_bar"
        name = "%s trend bar (big body, small wicks: one side in control)" % col
        lean = "bullish" if col == "green" else "bearish" if col == "red" else "neutral"
    elif body <= SMALL_BODY:
        kind, name, lean = "spinning_top", "%s spinning top (small body, wicks both sides: indecision)" % col, "neutral"
    else:
        kind, name = "normal", "%s normal bar" % col
        lean = "bullish" if col == "green" else "bearish" if col == "red" else "neutral"
    third = "top" if loc >= 0.67 else "bottom" if loc <= 0.33 else "middle"
    return {"kind": kind, "name": name, "lean": lean, "color": col, "range": round(rng, 4),
            "size": round(rng / avg_range, 2) if avg_range else None,
            "body": round(body, 2), "upper": round(up, 2), "lower": round(lo, 2),
            "close_loc": round(loc, 2), "third": third}


def traits(s):
    """One line of a shape() dict's measurements."""
    size = "" if s.get("size") is None else " (%.1fx the day's average bar)" % s["size"]
    return ("range %.2f%s, body %.0f%%, upper wick %.0f%%, lower wick %.0f%%, closed in the %s third (%.0f%%)"
            % (s["range"], size, 100 * s["body"], 100 * s["upper"], 100 * s["lower"], s["third"],
               100 * s["close_loc"]))


def relation(b, prev):
    """How a bar relates to the one before it, as a list of short phrases."""
    if not has_ohlc(prev):
        return []
    out = []
    if b["h"] <= prev["h"] and b["l"] >= prev["l"]:
        out.append("inside bar")          # compression inside the previous range
    elif b["h"] > prev["h"] and b["l"] < prev["l"]:
        out.append("outside bar")         # took out both sides
    else:
        out.append("higher high" if b["h"] > prev["h"] else "lower high")
        out.append("higher low" if b["l"] > prev["l"] else "lower low")
    # Engulfing: the body covers a real previous body, and the colors are opposite
    p_hi, p_lo = max(prev["o"], prev["c"]), min(prev["o"], prev["c"])
    b_hi, b_lo = max(b["o"], b["c"]), min(b["o"], b["c"])
    prev_body = (p_hi - p_lo) / ((prev["h"] - prev["l"]) or EPS)
    if (prev_body >= ENGULF_MIN and b_hi >= p_hi and b_lo <= p_lo
            and (b["c"] - b["o"]) * (prev["c"] - prev["o"]) < 0):
        out.append("bullish engulfing" if b["c"] > b["o"] else "bearish engulfing")
    return out


def structure(bars, n=6, avg_range=None):
    """The swing structure of the last n bars: (key, line). Key is rising, falling,
    tight or choppy."""
    last = [b for b in bars if has_ohlc(b)][-n:]
    if len(last) < 3:
        return None, "too few bars to read the structure"
    highs, lows = [b["h"] for b in last], [b["l"] for b in last]
    hh = sum(highs[i] > highs[i - 1] for i in range(1, len(last)))
    ll = sum(lows[i] < lows[i - 1] for i in range(1, len(last)))
    span = max(highs) - min(lows)
    avg = avg_range or sum(b["h"] - b["l"] for b in last) / len(last)
    if hh >= len(last) - 2 and ll <= 1:
        key, words = "rising", "rising: mostly higher highs"
    elif ll >= len(last) - 2 and hh <= 1:
        key, words = "falling", "falling: mostly lower lows"
    elif span <= 2.5 * avg:
        key, words = "tight", "sideways and tight: a range or coil"
    else:
        key, words = "choppy", "choppy: swings both ways"
    return key, "last %d bars %s; high %.2f, low %.2f, span %.2f" % (len(last), words, max(highs), min(lows), span)


def read_trigger(day_bars, slot, n=6):
    """The candle read of one trigger bar, from {slot: bar} of its session.
    Returns a dict, or None when the bar or its prices are missing.

    For a long entry (the ranker is long only) "fit" says how the trigger bar
    backs it: "strong" when it leans bullish and closed in the top third,
    "weak" when it leans bearish or closed in the bottom third, else "mixed"."""
    bar = (day_bars or {}).get(slot)
    if not has_ohlc(bar):
        return None
    upto = [day_bars[s] for s in sorted(day_bars) if s <= slot and has_ohlc(day_bars[s])]
    avg = sum(b["h"] - b["l"] for b in upto) / len(upto)
    s = shape(bar, avg)
    rel = relation(bar, day_bars.get(slot - 1))
    key, line = structure(upto, n, avg)
    if s["lean"] == "bullish" and s["third"] == "top":
        fit = "strong"
    elif s["lean"] == "bearish" or s["third"] == "bottom":
        fit = "weak"
    else:
        fit = "mixed"
    return {"kind": s["kind"], "name": s["name"], "lean": s["lean"], "fit": fit,
            "traits": traits(s), "relation": rel, "structure": key, "structure_note": line, "shape": s}


def describe(bars, last=3):
    """Text lines for the last `last` bars of a list (the command line view)."""
    bars = [b for b in bars if has_ohlc(b)]
    if len(bars) < 2:
        return ["not enough completed bars yet"]
    avg = sum(b["h"] - b["l"] for b in bars) / len(bars)
    lines = ["%d completed bars, average range %.2f" % (len(bars), avg)]
    for i in range(max(1, len(bars) - last), len(bars)):
        b = bars[i]
        s = shape(b, avg)
        lines.append("  %s O %.2f H %.2f L %.2f C %.2f: %s" % (b.get("time", "#%d" % i), b["o"], b["h"], b["l"], b["c"],
                                                                s["name"]))
        lines.append("         %s; %s" % (traits(s), ", ".join(relation(b, bars[i - 1])) or "-"))
    lines.append("  structure: %s" % structure(bars, 6, avg)[1])
    return lines


def main(argv=None):
    """Today's last completed bars for each ticker, from the Time Machine's own fetch."""
    import importlib.util
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("trader_timemachine_for_candles", os.path.join(here, "timemachine.py"))
    tm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tm)
    syms = (argv if argv is not None else sys.argv[1:]) or ["SPY"]
    for sym in syms:
        try:
            _, bars, _ = tm.parse_bars(tm.chart_result(tm.fetch_chart(sym), sym), tm.parse_now(None))
        except tm.TMError as e:
            print("%s: %s" % (sym, e))
            continue
        days = tm.split_sessions(bars)
        today = days[max(days)] if days else {}
        day = []
        for slot in sorted(today):
            b = dict(today[slot])
            m = 9 * 60 + 30 + 5 * slot
            b["time"] = "%02d:%02d" % (m // 60, m % 60)   # the bar's start time
            day.append(b)
        print("%s  %s" % (sym, max(days) if days else ""))
        print("\n".join(describe(day)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
