"""Session volume profile: POC (point of control), VAH and VAL.

POC = the price bin where the most volume traded today.
Value area = the bins around the POC holding 70% of the day's volume;
VAH / VAL are its high and low.

Built from Yahoo's free 1-minute bars. Each bar's volume is spread evenly
across the price bins its high-low range covers (Yahoo gives no tick data,
so this is an estimate). Bars with volume above 20x the day's median are
treated as data errors and dropped (Yahoo's free bars sometimes carry volumes 10x to 100x too big).

How to read it: price above the POC = buyers in control, below = sellers in control.
A trigger away from the POC in the direction of control is the stronger kind; a
trigger into the POC, or inside the value area while price balances around the POC,
is weaker. It describes where volume traded; it is not a signal on its own.

Usage: python3 poc.py SPY NVDA
"""
import json
import statistics
import sys
import urllib.request
import datetime
from collections import defaultdict

VALUE_AREA = 0.70
OUTLIER_X = 20  # drop bars with volume above this multiple of the median


def bin_size(price):
    """Price step for the profile: about 0.01% of the price, rounded to a tidy cent value."""
    for step in (0.01, 0.02, 0.05, 0.10, 0.25):
        if step >= price * 0.0001:
            return step
    return 0.50


def one_minute_bars(sym):
    """Today's regular-session 1-minute bars as (time, high, low, close, volume)."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1m&range=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.load(urllib.request.urlopen(req))["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    off = d["meta"]["gmtoffset"]
    out = []
    for t, h, l, c, v in zip(d["timestamp"], q["high"], q["low"], q["close"], q["volume"]):
        if h is None or not v:
            continue
        hm = datetime.datetime.fromtimestamp(t + off, datetime.UTC).strftime("%H:%M")
        if "09:30" <= hm < "16:00":
            out.append((hm, h, l, c, v))
    return out, d["meta"]["regularMarketPrice"]


def profile(bars, step):
    """{bin price: volume}, spreading each bar's volume over the bins it touched."""
    prof = defaultdict(float)
    for _, h, l, _, v in bars:
        lo, hi = round(l / step), round(h / step)
        n = hi - lo + 1
        for k in range(lo, hi + 1):
            prof[k] += v / n
    return prof


def value_area(prof):
    """POC bin, then grow outward (the busier neighbour first) until 70% of volume is inside."""
    total = sum(prof.values())
    poc = max(prof, key=prof.get)
    lo = hi = poc
    inside = prof[poc]
    while inside < VALUE_AREA * total:
        up, down = prof.get(hi + 1, 0.0), prof.get(lo - 1, 0.0)
        if up == 0 and down == 0:
            break
        if up >= down:
            hi += 1
            inside += up
        else:
            lo -= 1
            inside += down
    return poc, lo, hi


def drop_outliers(bars, x=OUTLIER_X):
    """(clean bars, number dropped): bars over `x` times the median volume are data errors.
    The 9:30 opening minute is busy by nature and is always kept."""
    if not bars:
        return [], 0
    med = statistics.median(b[4] for b in bars)
    clean = [b for b in bars if b[0] == "09:30" or b[4] <= x * med]
    return clean, len(bars) - len(clean)


def main(argv=None):
    for sym in (argv if argv is not None else sys.argv[1:]) or ["SPY"]:
        report(sym, *one_minute_bars(sym))


def report(sym, bars, last):
    """Print the POC, the value area and the three busiest bins for one ticker."""
    clean, dropped = drop_outliers(bars)
    if not clean:
        print(f"{sym}  no regular-session bars yet")
        return
    step = bin_size(last)
    prof = profile(clean, step)
    poc, lo, hi = value_area(prof)
    print(f"{sym}  last {last:.2f}  ({len(clean)} one-minute bars to {clean[-1][0]} ET, "
          f"{dropped} outlier bar(s) dropped, bins of {step:.2f})")
    print(f"  POC {poc * step:.2f}   value area {lo * step:.2f} to {hi * step:.2f} (70% of volume)")
    # The three busiest bins, to see if the POC is a clear peak or a tie
    top = sorted(prof, key=prof.get, reverse=True)[:3]
    print("  busiest bins: " + ", ".join(f"{k * step:.2f} ({prof[k] / 1e6:.2f}M)" for k in top))


if __name__ == "__main__":
    main()
