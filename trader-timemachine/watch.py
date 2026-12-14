"""Candle-close watch: the last completed 5-minute bars with their relative volume.

For each ticker it prints the last price, the low of day, the day's RVOL (relative
volume) so far, and the last 3 completed 5-minute bars, each with its volume and
RVOL. RVOL = the bar's volume / the average volume of the same 5-minute slot over
the last 20 sessions.

Bad bars: Yahoo's free bars sometimes carry a volume 10x to 100x too big. A bar over
10x its session's median bar is marked BAD DATA, its RVOL is not printed, and it is
left out of the day's RVOL and of the baseline (the same rule as rank_setups.py).

The last bar Yahoo returns is usually still forming; it is printed last and marked
"forming". It describes bars only; it is not a signal on its own.

Usage: python3 watch.py SPY NVDA
"""
import datetime
import json
import statistics
import sys
import urllib.request
from collections import defaultdict

LOOKBACK = 20   # past sessions in the volume baseline
BAD_X = 10      # a bar over this multiple of its session's median bar is a data error
SHOW = 3        # completed bars to print


def fetch(sym):
    """60 days of 5-minute regular-session bars as (date, HH:MM, H, L, C, V) in New York
    time, plus the last price."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=5m&range=60d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.load(urllib.request.urlopen(req, timeout=20))["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    off = d["meta"]["gmtoffset"]  # New York offset from UTC, in seconds
    rows = []
    for t, h, l, c, v in zip(d["timestamp"], q["high"], q["low"], q["close"], q["volume"]):
        if h is None:
            continue
        ts = datetime.datetime.fromtimestamp(t + off, datetime.timezone.utc)
        hm = ts.strftime("%H:%M")
        if "09:30" <= hm < "16:00":
            rows.append((ts.date(), hm, h, l, c, v or 0))
    return rows, d["meta"]["regularMarketPrice"]


def bad_times(bars, x=BAD_X):
    """Bar times (HH:MM) whose volume is over `x` times the session's median bar.
    The 9:30 bar is busy by nature and is never flagged."""
    vols = [b[5] for b in bars if b[1] != "09:30" and b[5]]
    if len(vols) < 6:
        return set()
    med = statistics.median(vols)
    return {b[1] for b in bars if b[1] != "09:30" and med > 0 and b[5] > x * med}


def slot_averages(rows, today, lookback=LOOKBACK):
    """{HH:MM: average volume} over the last `lookback` sessions before today, bad bars left out."""
    by_day = defaultdict(list)
    for r in rows:
        if r[0] != today:
            by_day[r[0]].append(r)
    slot = defaultdict(list)
    for day in sorted(by_day)[-lookback:]:
        bad = bad_times(by_day[day])
        for r in by_day[day]:
            if r[1] not in bad:
                slot[r[1]].append(r[5])
    return {k: sum(v) / len(v) for k, v in slot.items() if v}


def report(sym, rows, last, forming=True):
    """Print the watch lines for one ticker. `forming`: the last bar is still building."""
    today = rows[-1][0]
    bars = [r for r in rows if r[0] == today]
    done = bars[:-1] if forming else bars
    avg = slot_averages(rows, today)
    bad = bad_times(done)

    # Day so far: today's volume vs the average volume up to the same time, bad bars left out
    good = [r for r in done if r[1] not in bad]
    cum_today = sum(r[5] for r in good)
    cum_avg = sum(avg.get(r[1], 0) for r in good)
    day_rvol = cum_today / cum_avg if cum_avg else 0
    low_day = min(r[3] for r in bars)
    note = f"  ({len(bad)} bad bar(s) left out)" if bad else ""
    print(f"{sym} last {last:.2f}  low of day {low_day:.2f}  day RVOL {day_rvol:.2f}x{note}")

    shown = done[-SHOW:] + ([bars[-1]] if forming else [])
    for r in shown:
        _, t, h, l, c, v = r
        tag = "forming" if forming and r is bars[-1] else ""
        if t in bad:
            rv = "RVOL  --   BAD DATA"
        else:
            rv = f"RVOL {v / avg[t]:.2f}x" if avg.get(t) else "RVOL  --"
        print(f"  {t} H {h:.2f} L {l:.2f} C {c:.2f}  vol {v / 1e6:.2f}M  {rv} {tag}".rstrip())


def main(argv=None):
    for sym in (argv if argv is not None else sys.argv[1:]) or ["SPY"]:
        report(sym, *fetch(sym))


if __name__ == "__main__":
    main()
