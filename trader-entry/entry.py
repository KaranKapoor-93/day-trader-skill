#!/usr/bin/env python3
"""Entry Timer for trader-entry: watches a setup bar by bar and says the
moment to get in. Standard library only. Long side only. It never places an order.

    python3 entry.py check TSLA                          # opening-range breakout, 5-minute bars
    python3 entry.py check TSLA --now "2026-10-19 10:15" --offline TSLA.json
    python3 entry.py check TSLA --setup level --level 371.20    # first close above a price
    python3 entry.py check TSLA --interval 1m --min-volume-x 1.5 --write
    python3 entry.py watch TSLA --every 30 --until 15:30  # one line per closed bar
    python3 entry.py watchlist                            # every hit in trader/watchlist.json

Setups (v2 plans longs only):
  orb    opening-range breakout. The range is the high and low of the first
         --or-minutes (default 15: the 9:30, 9:35 and 9:40 five-minute bars).
         It triggers on the first COMPLETED bar after the range that CLOSES
         above the range high. A wick above the high is not a trigger.
  level  the first completed bar that closes above --level (for example a
         20-day high from trader-scanner).
  vwap   VWAP reclaim. VWAP is the session's volume-weighted average of the
         typical price (high + low + close) / 3 from 9:30. It triggers on the
         first completed bar that closes ABOVE VWAP right after a bar that
         closed at or under it. Stop reference: the lowest low of that dip.
  sma    SMA crossover. The --fast (9) simple average of closes crosses above
         the --slow (20) one: the first completed bar where fast > slow after
         a bar where fast <= slow. The previous session's bars seed the
         averages, so they are ready at the open. Stop reference: the lowest
         low of the last --fast bars.
  fvg    Fair value gap retest. A bullish gap forms when bar 1's high is under
         bar 3's low (three bars in a row): the gap is bar 1's high to bar 3's
         low, at least --min-gap-pct (0.05) of the price. It triggers on the
         first later bar that dips into the gap (low at or under its top) and
         closes back above its top. A low at or under the gap's bottom fills
         it and it no longer counts. Stop reference: the gap's bottom.
  pullback  Pullback to breakout. First a close above the opening-range high
         (or --level), and a close clear of the zone within --pullback-pct
         (0.10) of it, so price has left the level. Then the first later bar
         whose low comes back into that zone and closes above the level. A
         close back at or under the level is a failed breakout: it waits for
         a new one. Stop reference: the pullback bar's low (or the level, if
         lower).
  --min-volume-x X  the trigger bar also needs at least X times the average
         volume of the opening-range bars (the 9:30 bar carries the opening
         auction, so 1.0 is already a high bar).

A trigger's time is the trigger bar's CLOSE time (the 10:10 bar closes at
10:15 AM) and its price is that close, to the cent. Only bars on the interval
grid count (Yahoo's live tick, e.g. 10:49:45, is dropped) and a bar counts only
once it has closed: now >= its start + the interval.

Statuses: triggered; waiting (not open yet, range still forming, or no close
above the level yet); expired (no trigger by no_entries_after, default 15:30;
on a 1:00 p.m. early close the cutoff moves up three hours with the close);
no-data (the market is closed today or Yahoo sent no bars).

trader/config.json (optional): "no_entries_before" (09:45) and
"no_entries_after" (15:30), New York time.

watch wakes just after each bar closes (bars only change then), re-polls every
--every seconds (default 30) while Yahoo has not posted the new bar, prints one
line per closed bar and stops on a trigger (exit 0, writes trader/entry.json),
on expiry, at the close or at --until (exit 1). With --now or --offline it runs
on a simulated clock and replays the day without sleeping.

Data: Yahoo's free chart JSON (unofficial, can lag, bars not single trades)
  https://query2.finance.yahoo.com/v8/finance/chart/TSLA?range=1d&interval=5m
  falls back to query1 on HTTP 429 or 5xx; a 429 gets one retry after a pause.
  --offline PATH reads a saved chart JSON (.json or .json.gz) instead, or
  PATH/<TICKER>.json when PATH is a folder. Without --now, an offline file is
  read as of its own time (meta.regularMarketTime).

Exit codes: check 0 = triggered, 1 = anything else or an error. watch 0 on a
trigger, 1 otherwise. watchlist 0 when at least one symbol triggered.
"""

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
PAUSE = 0.5      # seconds between requests to the free endpoint
BACKOFF = 5.0    # seconds before the one retry after an HTTP 429
GRACE = 2        # seconds after a bar closes before watch asks for it
SETTLE = 60      # seconds a closed bar may wait for Yahoo's data to catch up
HOSTS = ("query2", "query1")
INTERVALS = {"1m": 60, "5m": 300}
DEFAULTS = {"no_entries_before": "09:45", "no_entries_after": "15:30"}
SIGNAL_SETUPS = ("vwap", "sma", "fvg", "pullback")   # setups that carry their own stop reference
SETUPS = ("orb", "level") + SIGNAL_SETUPS
SETUP_NAMES = {"vwap": "VWAP reclaim", "sma": "SMA crossover", "fvg": "fair value gap retest",
               "pullback": "pullback to breakout"}
WARMUP_BARS = 200   # previous-session bars kept to seed the sma setup's averages
EPOCH = datetime.datetime(1970, 1, 1)

NYSE_HOLIDAYS = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King, Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth National Independence Day",
    "2026-07-03": "Independence Day (observed)",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving Day",
    "2026-12-25": "Christmas Day",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King, Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth National Independence Day (observed)",
    "2027-07-05": "Independence Day (observed)",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving Day",
    "2027-12-24": "Christmas Day (observed)",
}
NYSE_EARLY_CLOSE = {  # 1:00 p.m. ET
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}
CALENDAR_YEARS = (2026, 2027)
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)


class EntryError(Exception):
    pass


# ---------------------------------------------------------------- time

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise.
    DST runs from 2:00 a.m. on the second Sunday of March to 2:00 a.m. on the
    first Sunday of November (US rule since 2007)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))   # 2:00 EST
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))    # 2:00 EDT
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)


def utc_of(ts):
    """Unix seconds -> naive UTC, without the machine's time zone."""
    return EPOCH + datetime.timedelta(seconds=int(ts))


def ts_of(utc):
    return int((utc.replace(tzinfo=None) - EPOCH).total_seconds())


def iso(utc):
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_now(text):
    """--now -> naive UTC. "2026-10-19 10:15" (or ...T10:15, or just 10:15 for
    today) is New York time; an offset or Z makes it absolute."""
    if not text:
        return utc_now()
    t = text.strip()
    if t.upper().endswith(" ET"):
        t = t[:-3].strip()
    if re.match(r"^\d{1,2}:\d{2}$", t):
        t = "%s %s" % (to_eastern(utc_now()).date().isoformat(), t.zfill(5))
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise EntryError('--now wants a New York time like "2026-10-19 10:15" (or ...Z for UTC)')
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise EntryError("%s wants a New York time like 15:30, not %r" % (what, text))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def hm(t):
    """10:10, 09:45: the contract's wall-clock form."""
    return "%02d:%02d" % (t.hour, t.minute)


def short(t):
    """9:45, 10:10: for sentences."""
    return "%d:%02d" % (t.hour, t.minute)


def ampm(t):
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def trading_day(d):
    """(is_trading_day, reason). Weekends and the NYSE holiday list."""
    if d.weekday() >= 5:
        return False, "weekend"
    name = NYSE_HOLIDAYS.get(d.isoformat())
    if name:
        return False, "NYSE holiday: " + name
    return True, ""


def session(d):
    """(open_time, close_time) in New York time, or None if closed all day."""
    ok, _ = trading_day(d)
    if not ok:
        return None
    return OPEN, (EARLY if d.isoformat() in NYSE_EARLY_CLOSE else CLOSE)


def next_open(d):
    nd = d + datetime.timedelta(days=1)
    for _ in range(15):
        if session(nd):
            return "%s 09:30" % nd.isoformat()
        nd += datetime.timedelta(days=1)
    return None


# ---------------------------------------------------------------- Yahoo

def yahoo_symbol(sym):
    return sym.upper().replace(".", "-")


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (yahoo_symbol(sym), rng, interval)


def chart_range(day, today, interval):
    """The smallest Yahoo range that still holds the session of `day`."""
    back = (today - day).days
    if back <= 0:
        return "1d"
    if back <= 6:
        return "5d"
    if interval == "1m":
        raise EntryError("Yahoo keeps 1-minute bars for about a week: use --interval 5m for %s" % day)
    if back <= 28:
        return "1mo"
    if back <= 58:
        return "60d"
    raise EntryError("Yahoo keeps 5-minute bars for about 60 days: %s is too far back" % day)


def _open_url(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _sleep(seconds):
    time.sleep(seconds)


def yahoo_get(path):
    """GET a Yahoo path: query2 first, query1 when query2 answers 429 or 5xx.
    An HTTP 429 gets one retry on the same host after BACKOFF seconds."""
    last = "no answer"
    for host in HOSTS:
        url = "https://%s.finance.yahoo.com%s" % (host, path)
        for attempt in (0, 1):
            try:
                return _open_url(url)
            except urllib.error.HTTPError as e:
                code, body = e.code, None
                try:
                    if code == 404:     # Yahoo says why in the body: an unknown ticker
                        body = e.read().decode("utf-8", "replace")
                except Exception:
                    body = None
                finally:
                    e.close()
                if code == 404:
                    if body:
                        return body
                    raise EntryError("Yahoo has no chart at %s (HTTP 404)" % url.split("?")[0])
                last = "HTTP %d" % code
                if code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if code == 429 or code >= 500:
                    break
                raise EntryError("Yahoo answered HTTP %d for %s" % (code, url.split("?")[0]))
            except urllib.error.URLError as e:
                last = "could not connect: %s" % (e.reason,)
                break
            except OSError as e:
                last = "network error: %s" % (e,)
                break
    raise EntryError("Yahoo did not answer (%s on query2 and query1): wait a minute and try again" % last)


def parse_chart(text, sym):
    """Yahoo chart JSON v8 -> {symbol, meta, bars, prev_close, data_time}.
    Bars with a null close are dropped here; off-grid ticks later."""
    try:
        data = json.loads(text)
        res = data["chart"]["result"]
    except (ValueError, KeyError, TypeError):
        raise EntryError("Yahoo returned something unexpected for %s" % sym)
    if not res:
        err = (data.get("chart") or {}).get("error") or {}
        raise EntryError("Yahoo has no data for %s: %s" % (sym, err.get("description") or "unknown ticker"))
    r = res[0] or {}
    meta = r.get("meta") or {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}

    def at(key, i):
        arr = q.get(key) or []
        return arr[i] if i < len(arr) else None

    bars = []
    for i, t in enumerate(r.get("timestamp") or []):
        c = at("close", i)
        if t is None or c is None:
            continue
        o, h, lo = at("open", i), at("high", i), at("low", i)
        bars.append({"t": int(t), "o": float(c if o is None else o), "h": float(c if h is None else h),
                     "l": float(c if lo is None else lo), "c": float(c), "v": int(at("volume", i) or 0)})
    return {"symbol": str(meta.get("symbol") or sym).upper(), "meta": meta, "bars": bars,
            "prev_close": meta.get("previousClose") or meta.get("chartPreviousClose"),
            "data_time": meta.get("regularMarketTime")}


def read_text(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def offline_file(path, sym):
    if os.path.isdir(path):
        for name in (sym + ".json", sym + ".json.gz", yahoo_symbol(sym) + ".json", yahoo_symbol(sym) + ".json.gz"):
            p = os.path.join(path, name)
            if os.path.exists(p):
                return p
        raise EntryError("no offline file for %s in %s (want %s.json)" % (sym, path, sym))
    if not os.path.exists(path):
        raise EntryError("no offline file %s" % path)
    return path


def get_chart(sym, interval, day=None, offline=None, today=None, warmup=False):
    """Bars for one ticker, from Yahoo (range=1d for today) or a saved file.
    warmup asks for range=5d instead of 1d, so the previous session's bars can
    seed the sma setup's averages."""
    sym = sym.upper()
    if offline:
        f = offline_file(offline, sym)
        try:
            text = read_text(f)
        except (OSError, ValueError) as e:
            raise EntryError("could not read %s: %s" % (f, e))
    else:
        today = today or to_eastern(utc_now()).date()
        rng = chart_range(day or today, today, interval)
        if warmup and rng == "1d":
            rng = "5d"
        text = yahoo_get(chart_path(sym, rng, interval))
    ch = parse_chart(text, sym)
    if ch["symbol"] != yahoo_symbol(sym):
        raise EntryError("the chart file holds %s, not %s" % (ch["symbol"], sym))
    gran = ch["meta"].get("dataGranularity")
    if gran and gran != interval:
        raise EntryError("%s has %s bars, not %s: use --interval %s" % (sym, gran, interval, gran))
    return ch


# ---------------------------------------------------------------- the rule

def read_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except ValueError as e:
            raise EntryError("%s is not valid JSON: %s" % (path, e))
        for k in DEFAULTS:
            if doc.get(k):
                cfg[k] = doc[k]
    for k in DEFAULTS:
        parse_hhmm(cfg[k], k)
    return cfg


def r2(x):
    return None if x is None else round(float(x), 2) + 0.0   # + 0.0 turns -0.0 into 0.0


def early_cutoff(day, t, close_dt):
    """A cutoff on an early-close day moves up with the close: 15:30 (30 minutes
    before a 16:00 close) becomes 12:30 before a 1:00 p.m. close. A cutoff that
    is already before the early close stays."""
    at = datetime.datetime.combine(day, t)
    if at < close_dt:
        return at
    moved = at - (datetime.datetime.combine(day, CLOSE) - close_dt)
    return moved if moved.time() > OPEN else close_dt


def evaluate(chart, now_utc, setup="orb", or_minutes=15, interval="5m", level=None,
             min_volume_x=None, cfg=None, fast=9, slow=20, min_gap_pct=0.05, pullback_pct=0.10):
    """Pure function: the setup's status at now_utc from one session's bars."""
    cfg = cfg or dict(DEFAULTS)
    if interval not in INTERVALS:
        raise EntryError("--interval is 5m or 1m")
    step = INTERVALS[interval]
    if or_minutes <= 0 or (or_minutes * 60) % step:
        raise EntryError("--or-minutes must be a whole number of %s bars" % interval)
    if setup not in SETUPS:
        raise EntryError("--setup is one of %s" % ", ".join(SETUPS))
    if setup == "level" and level is None:
        raise EntryError("--setup level needs --level PRICE (for example a 20-day high)")
    if setup == "sma" and not (1 <= int(fast) < int(slow)):
        raise EntryError("--fast must be at least 1 and under --slow (got %s and %s)" % (fast, slow))
    n_or = or_minutes * 60 // step
    local = to_eastern(now_utc)
    day = local.date()
    res = {"symbol": chart["symbol"], "setup": setup, "side": "buy", "date": day.isoformat(),
           "interval": interval, "or_minutes": or_minutes, "now": local.strftime("%Y-%m-%d %H:%M:%S"), "status": "waiting",
           "phase": "", "reason": "", "opening_range": None, "level": None, "trigger": None,
           "last": None, "forming": None, "min_volume_x": min_volume_x,
           "prev_close": chart.get("prev_close"), "calendar_known": day.year in CALENDAR_YEARS, "_bars": []}
    dt = chart.get("data_time")
    res["data_time"] = to_eastern(utc_of(dt)).strftime("%Y-%m-%d %H:%M:%S") if dt else None
    ok, why = trading_day(day)
    if not ok:
        res.update(status="no-data", phase="closed", reason="the NYSE is closed today (%s)" % why,
                   next_open=next_open(day))
        return res
    o, c = session(day)
    open_dt = datetime.datetime.combine(day, o)
    close_dt = datetime.datetime.combine(day, c)
    early = c != CLOSE
    before = datetime.datetime.combine(day, parse_hhmm(cfg["no_entries_before"], "no_entries_before"))
    cutoff = early_cutoff(day, parse_hhmm(cfg["no_entries_after"], "no_entries_after"), close_dt)
    or_end = open_dt + datetime.timedelta(minutes=or_minutes)
    res.update(opens=hm(o), closes=hm(c), early_close=NYSE_EARLY_CLOSE.get(day.isoformat()),
               no_entries_before=hm(before), no_entries_after=hm(cutoff))

    by_slot, warm = {}, []
    for b in chart["bars"]:
        if b["t"] % step:
            continue                       # Yahoo's live tick (10:49:45) is not a bar
        et = to_eastern(utc_of(b["t"]))
        if et.date() < day and OPEN <= et.time() < CLOSE:
            warm.append(b)                 # an earlier session: seeds the sma averages
            continue
        if et.date() != day or not (open_dt <= et < close_dt):
            continue
        slot = int((et - open_dt).total_seconds()) // step
        by_slot[slot] = dict(b, et=et, end=et + datetime.timedelta(seconds=step), slot=slot)
    bars, pending = [], None
    now_ts = ts_of(now_utc)
    top = max(by_slot) if by_slot else -1
    for slot in sorted(by_slot):
        b = by_slot[slot]
        end_ts = b["t"] + step
        if end_ts <= now_ts:
            # Closed by the clock. On live data it counts once Yahoo has caught up: its last
            # trade is at or after the close, a later bar exists, or a minute has passed.
            if dt is None or dt >= end_ts or slot < top or now_ts >= end_ts + SETTLE:
                bars.append(b)
            else:
                pending = b
                res["forming"] = {"bar_start": hm(b["et"]), "closes": ampm(b["end"]), "price": r2(b["c"])}
                res["lag_note"] = ("Yahoo's last trade is %s, before the %s bar's close: it counts once Yahoo "
                                   "catches up (a minute at most)" % (to_eastern(utc_of(dt)).strftime("%H:%M:%S"),
                                                                       short(b["et"])))
        elif b["et"] <= local:
            res["forming"] = {"bar_start": hm(b["et"]), "closes": ampm(b["end"]), "price": r2(b["c"])}
    res["_bars"] = bars
    res["bars_closed"] = len(bars)

    if local < open_dt:
        res.update(phase="pre-open", reason="the NYSE opens at 9:30%s" % (
            " and the %d-minute range is set at %s" % (or_minutes, short(or_end)) if setup == "orb" else ""))
        return res

    or_bars = [b for b in bars if b["slot"] < n_or]
    avg_vol = (sum(b["v"] for b in or_bars) / float(len(or_bars))) if or_bars else None
    if or_bars:
        res["opening_range"] = {"high": r2(max(b["h"] for b in or_bars)), "low": r2(min(b["l"] for b in or_bars)),
                                "minutes": or_minutes, "bars": len(or_bars), "of": n_or,
                                "complete": local >= or_end, "avg_volume": int(round(avg_vol))}
    if setup in SIGNAL_SETUPS:
        warm.sort(key=lambda b: b["t"])
        ctx = {"bars": bars, "warm": warm[-WARMUP_BARS:], "before": before, "cutoff": cutoff, "local": local,
               "close_dt": close_dt, "early": early, "pending": pending, "avg_vol": avg_vol, "n_or": n_or,
               "or_bars": or_bars, "or_end": or_end, "level": level, "min_volume_x": min_volume_x,
               "fast": int(fast), "slow": int(slow), "min_gap_pct": float(min_gap_pct),
               "pullback_pct": float(pullback_pct), "dt": dt}
        return evaluate_signal(res, setup, ctx)
    if setup == "orb":
        if local < or_end:
            res.update(phase="forming", reason="%d of %d range bars closed; the range is set at %s" % (
                len(or_bars), n_or, short(or_end)))
            return res
        if not or_bars:
            res.update(status="no-data", phase="open", reason="Yahoo sent no bars for the opening range")
            return res
        lvl = max(b["h"] for b in or_bars)
    else:
        lvl = float(level)
    res["level"] = r2(lvl)

    first_slot = n_or if setup == "orb" else 0
    trig, thin = None, []
    for b in bars:
        if b["slot"] < first_slot or b["end"] < before or b["end"] > cutoff:
            continue
        if b["c"] > lvl:
            vx = (b["v"] / avg_vol) if avg_vol else None
            if min_volume_x and (vx is None or vx < min_volume_x):
                thin.append(b)
                continue
            trig = b
            break
    last = bars[-1] if bars else None
    if last:
        res["last"] = {"bar_start": hm(last["et"]), "close": r2(last["c"]),
                       "vs_level_pct": r2(100.0 * (last["c"] / lvl - 1))}

    if trig:
        vx = (trig["v"] / avg_vol) if avg_vol else None
        res.update(status="triggered", phase="open" if local < close_dt else "after-close",
                   reason="the %s bar closed above %s" % (short(trig["et"]), "the range high" if setup == "orb" else "the level"))
        res["trigger"] = {"time": ampm(trig["end"]), "close_time": hm(trig["end"]), "bar_start": hm(trig["et"]),
                          "bar_index": trig["slot"], "price": r2(trig["c"]), "close": trig["c"],
                          "volume": trig["v"], "volume_x": r2(vx), "pct_over": r2(100.0 * (trig["c"] / lvl - 1))}
        res["minutes_since"] = int((local - trig["end"]).total_seconds() // 60)
        if dt and utc_of(dt) < eastern_to_utc(trig["end"]):
            res["data_note"] = ("Yahoo's last trade is %s, before this bar closed: its close can still move a cent or two"
                                % to_eastern(utc_of(dt)).strftime("%H:%M:%S"))
        return res
    if not bars:
        res.update(status="no-data", phase="open", reason="Yahoo sent no bars for %s yet" % day.isoformat())
        return res
    what = "close above the range high $%.2f" % lvl if setup == "orb" else "close above $%.2f" % lvl
    if local >= cutoff and not (pending and pending["end"] <= cutoff):
        res.update(status="expired", phase="after-close" if local >= close_dt else "after-cutoff",
                   reason="no %s by %s, the last time for a new entry%s" % (
                       what, short(cutoff), " (1:00 p.m. early close today)" if early else ""))
        return res
    res["phase"] = "open"
    if last["c"] > lvl and last in thin:
        res["reason"] = "the %s bar closed above at $%.2f but on %.2fx the range's volume, under your %.2fx" % (
            short(last["et"]), last["c"], last["v"] / avg_vol if avg_vol else 0, min_volume_x)
    elif last["c"] > lvl and last["end"] < before:
        res["reason"] = "the %s bar closed above at $%.2f, but no entries before %s (config)" % (
            short(last["et"]), last["c"], short(before))
    else:
        gap = lvl - last["c"]
        res["reason"] = "last close $%.2f (%s bar), $%.2f %s %s (%+.2f%%)" % (
            last["c"], short(last["et"]), abs(gap), "under" if gap >= 0 else "over",
            "the range high $%.2f" % lvl if setup == "orb" else "the level $%.2f" % lvl,
            100.0 * (last["c"] / lvl - 1))
    return res


def _sma(vals, n):
    return sum(vals[-n:]) / float(n) if len(vals) >= n else None


def evaluate_signal(res, setup, ctx):
    """vwap, sma, fvg and pullback: the first COMPLETED bar inside the entry window
    that fires the rule. Each sets a stop reference too: the price that proves the
    signal wrong, which trader-exit uses as the default stop."""
    bars, before, cutoff, local = ctx["bars"], ctx["before"], ctx["cutoff"], ctx["local"]
    avg_vol, mvx = ctx["avg_vol"], ctx["min_volume_x"]
    notes, thin = {}, []
    res["_notes"] = notes

    def window(b):
        return before <= b["end"] <= cutoff

    def loud(b):
        """The volume check, when there is one. A thin bar is noted and skipped."""
        if not mvx:
            return True
        if avg_vol and b["v"] / avg_vol >= mvx:
            return True
        thin.append(b)
        return False

    trig, info, wait, params = None, {}, "", {}

    if setup == "vwap":
        pv = vol = 0.0
        prev_under, dip, vw = None, None, None
        for b in bars:
            typical = (b["h"] + b["l"] + b["c"]) / 3.0
            pv += typical * max(b["v"], 0)
            vol += max(b["v"], 0)
            vw = pv / vol if vol else typical
            under = b["c"] <= vw
            if under:
                dip = b["l"] if dip is None else min(dip, b["l"])
                notes[b["slot"]] = "under VWAP $%.2f" % vw
            else:
                notes[b["slot"]] = "above VWAP $%.2f" % vw
                if prev_under:
                    if window(b) and loud(b):
                        trig = b
                        info = {"level": vw, "stop_ref": min(dip, b["l"]), "stop_label": "the low of the dip under VWAP",
                                "detail": "closed back above VWAP $%.2f after closing under it" % vw}
                        break
                    notes[b["slot"]] += ", a reclaim outside the entry window" if not window(b) else ", a reclaim on thin volume"
                dip = None
            prev_under = under
        if not trig and bars:
            info["level"] = vw
            c = bars[-1]["c"]
            res["needs"] = ("a close above VWAP $%.2f" % vw) if c <= vw else (
                "a dip under VWAP $%.2f, then a close back above" % vw)
            if c <= vw:
                wait = "last close $%.2f (%s bar), $%.2f under VWAP $%.2f: waiting for a close back above it" % (
                    c, short(bars[-1]["et"]), vw - c, vw)
            else:
                wait = "last close $%.2f (%s bar) is above VWAP $%.2f: a reclaim needs a close under VWAP first" % (
                    c, short(bars[-1]["et"]), vw)

    elif setup == "sma":
        n_f, n_s = ctx["fast"], ctx["slow"]
        params = {"fast": n_f, "slow": n_s, "warmup_bars": len(ctx["warm"])}
        closes = [w["c"] for w in ctx["warm"]]
        lows = [w["l"] for w in ctx["warm"]]
        prev, f, s = None, None, None
        for b in bars:
            closes.append(b["c"])
            lows.append(b["l"])
            f, s = _sma(closes, n_f), _sma(closes, n_s)
            if s is None:
                notes[b["slot"]] = "averages warming up (%d of %d bars)" % (len(closes), n_s)
                continue
            notes[b["slot"]] = "SMA%d $%.2f %s SMA%d $%.2f" % (n_f, f, "above" if f > s else "at or under", n_s, s)
            if prev and prev[0] <= prev[1] and f > s:
                if window(b) and loud(b):
                    trig = b
                    info = {"level": s, "stop_ref": min(lows[-n_f:]),
                            "stop_label": "the lowest low of the last %d bars" % n_f,
                            "detail": "SMA%d $%.2f crossed above SMA%d $%.2f" % (n_f, f, n_s, s)}
                    break
                notes[b["slot"]] += ", crossed outside the entry window" if not window(b) else ", crossed on thin volume"
            prev = (f, s)
        if not trig:
            info["level"] = s
            if s is not None:
                res["distance_pct"] = r2(100.0 * abs(f - s) / s)    # how far the averages are from crossing
                res["needs"] = ("SMA%d $%.2f to cross above SMA%d $%.2f" % (n_f, f, n_s, s)) if f <= s else (
                    "SMA%d to dip under SMA%d $%.2f first" % (n_f, n_s, s))
            if s is None:
                wait = "SMA%d needs %d closed bars, %d so far" % (n_s, n_s, len(closes))
            elif f > s:
                wait = "SMA%d $%.2f is already above SMA%d $%.2f: a crossover needs it to dip to or under first" % (
                    n_f, f, n_s, s)
            else:
                wait = "SMA%d $%.2f is $%.2f under SMA%d $%.2f: waiting for it to cross above" % (n_f, f, s - f, n_s, s)

    elif setup == "fvg":
        mg = ctx["min_gap_pct"]
        params = {"min_gap_pct": mg}
        gaps = []
        for j, b in enumerate(bars):
            hit = None
            for g in list(gaps):
                if b["l"] <= g["bottom"]:
                    gaps.remove(g)                 # traded through: the gap is filled
                    continue
                if b["l"] <= g["top"] and b["c"] > g["top"] and (hit is None or g["top"] > hit["top"]):
                    hit = g
            if hit:
                if window(b) and loud(b):
                    trig = b
                    info = {"level": hit["top"], "stop_ref": hit["bottom"], "stop_label": "the bottom of the fair value gap",
                            "gap": {"top": r2(hit["top"]), "bottom": r2(hit["bottom"]), "formed": hit["formed"]},
                            "detail": "dipped into the gap $%.2f to $%.2f (formed %s) and closed back above it" % (
                                hit["bottom"], hit["top"], hit["formed"])}
                    break
                notes[b["slot"]] = "retested the gap outside the entry window" if not window(b) else \
                    "retested the gap on thin volume"
            if j >= 2:
                a, mid = bars[j - 2], bars[j - 1]
                if (a["slot"] == b["slot"] - 2 and mid["slot"] == b["slot"] - 1 and a["h"] < b["l"]
                        and 100.0 * (b["l"] - a["h"]) / b["c"] >= mg):
                    gaps.append({"top": b["l"], "bottom": a["h"], "formed": ampm(b["end"])})
                    notes[b["slot"]] = "bullish gap $%.2f to $%.2f formed" % (a["h"], b["l"])
            if b["slot"] not in notes:
                notes[b["slot"]] = ("%d open gap%s" % (len(gaps), "" if len(gaps) == 1 else "s")) if gaps else "no open gap"
        if not trig:
            if gaps:
                g = max(gaps, key=lambda x: x["top"])
                info["level"] = g["top"]
                res["needs"] = "a dip into the gap $%.2f to $%.2f and a close above $%.2f" % (
                    g["bottom"], g["top"], g["top"])
                wait = ("%d open bullish gap%s; the highest is $%.2f to $%.2f (formed %s): waiting for a bar to dip "
                        "into it and close back above $%.2f" % (len(gaps), "" if len(gaps) == 1 else "s",
                                                                g["bottom"], g["top"], g["formed"], g["top"]))
            else:
                wait = "no open bullish fair value gap of %.2f%% of the price or more yet" % mg

    else:  # pullback
        if ctx["level"] is not None:
            lvl, first, name = float(ctx["level"]), 0, "the level"
        else:
            if local < ctx["or_end"]:
                res.update(phase="forming", reason="%d of %d range bars closed; the range is set at %s" % (
                    len(ctx["or_bars"]), ctx["n_or"], short(ctx["or_end"])))
                return res
            if not ctx["or_bars"]:
                res.update(status="no-data", phase="open", reason="Yahoo sent no bars for the opening range")
                return res
            lvl, first, name = max(b["h"] for b in ctx["or_bars"]), ctx["n_or"], "the range high"
        tol = lvl * (1 + ctx["pullback_pct"] / 100.0)
        params = {"pullback_pct": ctx["pullback_pct"], "level_from": "range high" if first else "--level"}
        broke, away, failed = None, False, None
        for b in bars:
            if b["slot"] < first:
                continue
            if broke is None:
                if b["c"] > lvl:
                    broke, away = b, b["c"] > tol
                    notes[b["slot"]] = "broke out above $%.2f: now waiting for a pullback" % lvl
                else:
                    notes[b["slot"]] = "$%.2f under $%.2f" % (lvl - b["c"], lvl)
                continue
            if b["c"] <= lvl:
                broke, away, failed = None, False, b
                notes[b["slot"]] = "closed back at or under $%.2f: a failed breakout, waiting for a new one" % lvl
                continue
            if not away:
                # still hugging the level: a pullback needs price to leave the zone first
                away = b["c"] > tol
                notes[b["slot"]] = "above $%.2f but not clear of it yet" % lvl if not away else \
                    "cleared $%.2f: now waiting for a pullback" % tol
                continue
            if b["l"] <= tol:
                if window(b) and loud(b):
                    trig = b
                    info = {"level": lvl, "stop_ref": min(b["l"], lvl),
                            "stop_label": "the pullback bar's low or the level, whichever is lower",
                            "detail": "pulled back to %s $%.2f (low $%.2f) after the %s breakout and closed above it" % (
                                name, lvl, b["l"], short(broke["et"]))}
                    break
                notes[b["slot"]] = "pulled back outside the entry window" if not window(b) else "pulled back on thin volume"
                continue
            notes[b["slot"]] = "holding above $%.2f (low $%.2f), no pullback yet" % (lvl, b["l"])
        info.setdefault("level", lvl)
        if not trig:
            if broke and away:
                res["needs"] = "a pullback to $%.2f-$%.2f that closes above $%.2f" % (lvl, tol, lvl)
            elif broke:
                res["needs"] = "a close above $%.2f (clear of the level), then a pullback" % tol
            else:
                res["needs"] = "a close above $%.2f, then a pullback" % lvl
            if broke:
                wait = ("broke out at %s ($%.2f); waiting for a pullback to within %.2f%% of %s $%.2f that closes "
                        "above it (last low $%.2f)" % (ampm(broke["end"]), broke["c"], ctx["pullback_pct"], name, lvl,
                                                       bars[-1]["l"]))
            elif failed:
                wait = ("the last breakout failed (the %s bar closed back at or under %s $%.2f); last close $%.2f: "
                        "waiting for a new close above it, then the pullback" % (short(failed["et"]), name, lvl,
                                                                                 bars[-1]["c"]))
            elif bars:
                wait = "no close above %s $%.2f yet (last close $%.2f): the breakout comes first, then the pullback" % (
                    name, lvl, bars[-1]["c"])

    lvl = info.get("level")
    res["level"] = r2(lvl)
    res["setup_params"] = params
    last = bars[-1] if bars else None
    if last:
        res["last"] = {"bar_start": hm(last["et"]), "close": r2(last["c"]),
                       "vs_level_pct": r2(100.0 * (last["c"] / lvl - 1)) if lvl else None}
    if trig:
        vx = (trig["v"] / avg_vol) if avg_vol else None
        res.update(status="triggered", phase="open" if local < ctx["close_dt"] else "after-close",
                   reason="the %s bar %s" % (short(trig["et"]), info["detail"]))
        res["trigger"] = {"time": ampm(trig["end"]), "close_time": hm(trig["end"]), "bar_start": hm(trig["et"]),
                          "bar_index": trig["slot"], "price": r2(trig["c"]), "close": trig["c"],
                          "volume": trig["v"], "volume_x": r2(vx), "pct_over": r2(100.0 * (trig["c"] / lvl - 1)),
                          "detail": info["detail"]}
        res["stop_ref"] = r2(info["stop_ref"])
        res["stop_ref_label"] = info["stop_label"]
        if info.get("gap"):
            res["gap"] = info["gap"]
        res["minutes_since"] = int((local - trig["end"]).total_seconds() // 60)
        dt = ctx["dt"]
        if dt and utc_of(dt) < eastern_to_utc(trig["end"]):
            res["data_note"] = ("Yahoo's last trade is %s, before this bar closed: its close can still move a cent or two"
                                % to_eastern(utc_of(dt)).strftime("%H:%M:%S"))
        return res
    if not bars:
        res.update(status="no-data", phase="open", reason="Yahoo sent no bars for %s yet" % res["date"])
        return res
    pending = ctx["pending"]
    if local >= cutoff and not (pending and pending["end"] <= cutoff):
        res.update(status="expired", phase="after-close" if local >= ctx["close_dt"] else "after-cutoff",
                   reason="no %s by %s, the last time for a new entry%s" % (
                       SETUP_NAMES[setup], short(cutoff), " (1:00 p.m. early close today)" if ctx["early"] else ""))
        return res
    res["phase"] = "open"
    if last in thin and avg_vol:
        res["reason"] = "the %s bar fired the %s rule but on %.2fx the range's volume, under your %.2fx" % (
            short(last["et"]), SETUP_NAMES[setup], last["v"] / avg_vol, mvx)
    else:
        res["reason"] = wait
    return res


def public(res):
    """The result without the internal bar list, ready for JSON."""
    return {k: v for k, v in res.items() if not k.startswith("_")}


def entry_doc(res, now_utc):
    """trader/entry.json, the contract shape (plus a plain-words reason)."""
    t = res.get("trigger") or {}
    orr = res.get("opening_range")
    doc = {"created_by": "trader-entry", "symbol": res["symbol"], "setup": res["setup"], "side": "buy",
           "date": res["date"], "status": res["status"], "time": t.get("time"), "bar_start": t.get("bar_start"),
           "bar_index": t.get("bar_index"), "price": t.get("price"), "level": res.get("level"),
           "interval": res["interval"],
           "opening_range": {"high": orr["high"], "low": orr["low"], "minutes": orr["minutes"]} if orr else None,
           "source": "yahoo", "checked_at": iso(now_utc), "reason": res.get("reason")}
    if res["setup"] in SIGNAL_SETUPS:
        doc["setup_params"] = res.get("setup_params") or {}
        if res.get("stop_ref") is not None:
            doc["stop_ref"] = res["stop_ref"]               # trader-exit's default stop for this setup
            doc["stop_ref_label"] = res.get("stop_ref_label")
        if res.get("gap"):
            doc["gap"] = res["gap"]
    return doc


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


# ---------------------------------------------------------------- words

LABEL = {"triggered": "TRIGGERED", "waiting": "WAITING", "expired": "EXPIRED", "no-data": "NO DATA"}
PHASE_LABEL = {"pre-open": "NOT OPEN YET", "forming": "RANGE FORMING", "closed": "MARKET CLOSED"}
SHORT = {"pre-open": "not open", "forming": "forming", "closed": "closed"}


def setup_name(res):
    if res["setup"] == "orb":
        return "opening-range breakout (%d-minute range)" % res["or_minutes"]
    if res["setup"] == "sma":
        p = res.get("setup_params") or {}
        return "SMA crossover (SMA%s over SMA%s)" % (p.get("fast", 9), p.get("slow", 20))
    if res["setup"] == "fvg":
        return "fair value gap retest"
    if res["setup"] == "pullback":
        frm = (res.get("setup_params") or {}).get("level_from")
        return "pullback to breakout (%s)" % ("the range high" if frm != "--level" else "your level")
    if res["setup"] in SETUP_NAMES:
        return SETUP_NAMES[res["setup"]]
    return "close above $%.2f" % res["level"] if res["level"] is not None else "close above a level"


def describe(res):
    """Plain lines for a person."""
    when = datetime.datetime.strptime(res["now"], "%Y-%m-%d %H:%M:%S")
    bars = "5-minute" if res["interval"] == "5m" else "1-minute"
    head = "%s  %s %s ET  %s on %s bars (Yahoo, free, can lag)" % (
        res["symbol"], when.strftime("%a %Y-%m-%d"), when.strftime("%H:%M"), setup_name(res), bars)
    if res.get("data_time") and res["data_time"] <= res["now"] and res["data_time"][:10] == res["date"]:
        head += ", data to %s" % res["data_time"][11:]
    out = [head]
    orr = res.get("opening_range")
    if orr:
        start = datetime.datetime.strptime(res["opens"], "%H:%M")
        end = start + datetime.timedelta(minutes=orr["minutes"])
        out.append("Opening range %s-%s: high $%.2f, low $%.2f (%d of %d bars%s)." % (
            short(start), short(end), orr["high"], orr["low"], orr["bars"], orr["of"],
            "" if orr["complete"] else ", still forming"))
    label = PHASE_LABEL.get(res["phase"]) or LABEL.get(res["status"], res["status"].upper())
    t = res.get("trigger")
    if t and res["setup"] in SIGNAL_SETUPS:
        out.append("TRIGGERED %s at $%.2f: the %s bar (bar %d) %s%s." % (
            t["time"], t["price"], short(datetime.datetime.strptime(t["bar_start"], "%H:%M")), t["bar_index"],
            t["detail"],
            (", %.2fx the range's volume" % t["volume_x"]) if res.get("min_volume_x") and t.get("volume_x") else ""))
        if res.get("stop_ref") is not None:
            out.append("Stop reference: $%.2f, %s ($%.2f a share under the entry). /trader-exit uses it by default." % (
                res["stop_ref"], res["stop_ref_label"], t["price"] - res["stop_ref"]))
    elif t:
        out.append("TRIGGERED %s at $%.2f: the %s bar (bar %d) closed above %s $%.2f (%+.2f%%%s)." % (
            t["time"], t["price"], short(datetime.datetime.strptime(t["bar_start"], "%H:%M")), t["bar_index"],
            "the range high" if res["setup"] == "orb" else "the level", res["level"], t["pct_over"],
            (", %.2fx the range's volume" % t["volume_x"]) if res.get("min_volume_x") and t.get("volume_x") else ""))
        step = INTERVALS[res["interval"]] // 60
        if res.get("minutes_since", 0) > step and res.get("last"):
            out.append("That was %d minutes ago; the last close is $%.2f (%s bar). A late entry is a different "
                       "trade: the price, the stop distance and the odds have moved." % (
                           res["minutes_since"], res["last"]["close"], res["last"]["bar_start"]))
        if res.get("data_note"):
            out.append(res["data_note"] + ".")
        if res.get("minutes_since", 0) > step:
            out.append("Nothing was placed.")
        else:
            out.append("This is the moment to get in, if you take the trade. Nothing was placed.")
        out.append("Next: set the stop and target BEFORE you buy: /trader-exit "
                   "(exit.py plan --from trader/entry.json).")
    else:
        out.append("%s  %s." % (label, res["reason"]))
        f = res.get("forming")
        if res.get("lag_note") and res["status"] == "waiting":
            out.append(res["lag_note"] + ".")
        elif f and res["status"] == "waiting" and res["phase"] in ("open", "forming"):
            out.append("The %s bar is still forming ($%.2f so far, closes %s); it does not count until it closes." % (
                f["bar_start"].lstrip("0"), f["price"], f["closes"]))
        if res["status"] == "expired":
            out.append("No entry on this setup today. Nothing was placed.")
        if res.get("next_open"):
            out.append("Next open: %s New York." % res["next_open"])
    if res.get("early_close"):
        out.append("Early close today at 1:00 p.m. (%s): no new entries after %s." % (
            res["early_close"], res["no_entries_after"]))
    if not res.get("calendar_known"):
        out.append("Holiday list covers %s only: check nyse.com for this date." % " and ".join(map(str, CALENDAR_YEARS)))
    return out


def bar_line(b, res):
    """One watch line for a bar that just closed."""
    start = short(b["et"])
    orr = res.get("opening_range") or {}
    lvl = res.get("level")
    t = res.get("trigger")
    n_or = orr.get("of") or 0
    if res["setup"] in SIGNAL_SETUPS:
        if t and t["bar_index"] == b["slot"]:
            note = "TRIGGERED: %s. Get in now if you take it: %s, $%.2f" % (t["detail"], t["time"], t["price"])
        else:
            note = (res.get("_notes") or {}).get(b["slot"], "")
        return "%5s bar  closed $%.2f  %s" % (start, b["c"], note)
    if res["setup"] == "orb" and b["slot"] < n_or:
        seen = [x for x in res["_bars"] if x["slot"] <= b["slot"]]
        note = "range so far $%.2f to $%.2f" % (min(x["l"] for x in seen), max(x["h"] for x in seen))
        if b["slot"] == n_or - 1:
            note = "opening range set: high $%.2f, low $%.2f" % (orr["high"], orr["low"])
    elif t and t["bar_index"] == b["slot"]:
        note = "TRIGGERED: closed above $%.2f (%+.2f%%). Get in now if you take it: %s, $%.2f" % (
            lvl, t["pct_over"], t["time"], t["price"])
    elif lvl is None:
        note = ""
    elif b["c"] > lvl:
        note = "above $%.2f" % lvl
        if res["setup"] == "level" or b["slot"] >= n_or:
            avg = orr.get("avg_volume")
            if res.get("min_volume_x") and avg:
                note += ", but volume %.2fx is under %.2fx" % (b["v"] / float(avg), res["min_volume_x"])
            elif b["end"] < datetime.datetime.combine(b["et"].date(), parse_hhmm(res["no_entries_before"], "x")):
                note += ", but no entries before %s" % res["no_entries_before"]
    else:
        note = "$%.2f under $%.2f" % (lvl - b["c"], lvl)
    return "%5s bar  closed $%.2f  %s" % (start, b["c"], note)


# ---------------------------------------------------------------- watch

class SimClock(object):
    """A clock that moves only when it sleeps: replays a day without waiting."""

    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += datetime.timedelta(seconds=max(1, int(round(seconds))))


def watch_loop(provider, clock, sleep, emit, opts, every=30, until=None, max_errors=5, on_trigger=None):
    """Poll bar by bar until a trigger (0), expiry, the close or --until (1).
    provider(now_utc) -> chart, clock() -> naive UTC, sleep(seconds), emit(line).
    It sleeps in steps of at most `every` seconds and re-reads the clock each time,
    so a computer that dozed off catches up as soon as it wakes."""
    step = INTERVALS[opts.get("interval", "5m")]
    printed, errors, said_preopen, first = -1, 0, False, True
    next_fetch = None
    while True:
        now = clock()
        if next_fetch is not None and now < next_fetch:
            sleep(max(1, min(every, (next_fetch - now).total_seconds())))
            continue
        local = to_eastern(now)
        day = local.date()
        s = session(day)
        if not s:
            emit("%s: market closed today (%s). Nothing to watch." % (day.isoformat(), trading_day(day)[1]))
            return 1, None
        open_dt = datetime.datetime.combine(day, s[0])
        close_dt = datetime.datetime.combine(day, s[1])
        if local < open_dt + datetime.timedelta(seconds=step):
            if not said_preopen:
                emit("%s ET  %s: watching from the first bar's close at %s." % (
                    local.strftime("%H:%M"), "not open yet" if local < open_dt else "open, no bar closed yet",
                    short(open_dt + datetime.timedelta(seconds=step))))
                said_preopen = True
            next_fetch = eastern_to_utc(open_dt) + datetime.timedelta(seconds=step + GRACE)
            continue
        try:
            chart = provider(now)
            errors = 0
        except EntryError as e:
            errors += 1
            emit("%s ET  could not read bars: %s" % (local.strftime("%H:%M:%S"), e))
            if errors >= max_errors:
                emit("Stopping after %d failed reads in a row." % errors)
                return 1, None
            next_fetch = now + datetime.timedelta(seconds=every)
            continue
        res = evaluate(chart, now, **opts)
        bars = res["_bars"]
        lines = describe(res)
        fresh = first
        if first:
            emit(lines[0])
            if len(lines) > 1 and lines[1].startswith("Opening range"):
                emit(lines[1])
            if bars and not res.get("trigger"):
                emit(bar_line(bars[-1], res))
            printed = bars[-1]["slot"] if bars else -1
            first = False
        else:
            for b in bars:
                if b["slot"] > printed:
                    emit(bar_line(b, res))
                    printed = b["slot"]
        if res["status"] == "triggered":
            for line in lines[1:]:
                if line.startswith("Opening range") or (line.startswith("TRIGGERED") and not fresh):
                    continue
                emit(line)
            if on_trigger:
                on_trigger(res, now)
            return 0, res
        if res["status"] == "expired" or local >= close_dt:
            emit("EXPIRED  %s." % (res["reason"] or "the market closed without a trigger"))
            return 1, res
        if until and local >= until:
            emit("Stopped at --until %s without a trigger. %s." % (short(until), res["reason"]))
            return 1, res
        # sleep until just after the next bar closes; poll every `every` seconds if Yahoo is behind
        cur_slot = int((local - open_dt).total_seconds()) // step
        expected_last = cur_slot - 1
        behind = (not bars) or bars[-1]["slot"] < expected_last
        if behind:
            wait = every
        else:
            nxt = open_dt + datetime.timedelta(seconds=(cur_slot + 1) * step + GRACE)
            wait = (nxt - local).total_seconds()
        cutoff = datetime.datetime.combine(day, parse_hhmm(res.get("no_entries_after") or "15:30", "cutoff"))
        for stop_at in (until, cutoff, close_dt):
            if stop_at and stop_at > local:
                wait = min(wait, (stop_at - local).total_seconds())
        next_fetch = now + datetime.timedelta(seconds=max(1, wait))


# ---------------------------------------------------------------- commands

def _opts(a, cfg):
    if a.side in ("sell", "short"):
        raise EntryError("v2 plans longs only: no short entries. Watch for a buy (--side buy) instead.")
    if a.level is not None and a.setup not in ("level", "pullback"):
        raise EntryError("--level is for --setup level or pullback (an orb's level is its range high)")
    if a.min_volume_x is not None and a.min_volume_x <= 0:
        raise EntryError("--min-volume-x must be above 0")
    if a.level is not None and a.level <= 0:
        raise EntryError("--level must be a price above 0")
    if a.min_gap_pct < 0:
        raise EntryError("--min-gap-pct can not be negative")
    if a.pullback_pct < 0:
        raise EntryError("--pullback-pct can not be negative")
    return {"setup": a.setup, "or_minutes": a.or_minutes, "interval": a.interval, "level": a.level,
            "min_volume_x": a.min_volume_x, "cfg": cfg, "fast": a.fast, "slow": a.slow,
            "min_gap_pct": a.min_gap_pct, "pullback_pct": a.pullback_pct}


def _load(a, sym, now):
    """(chart, now). An offline file without --now is read as of its own time."""
    real_today = to_eastern(utc_now()).date()
    if a.offline and now is None:
        ch = get_chart(sym, a.interval, offline=a.offline)
        return ch, (utc_of(ch["data_time"]) if ch.get("data_time") else utc_now())
    now = now or utc_now()
    return get_chart(sym, a.interval, to_eastern(now).date(), a.offline, real_today, warmup=a.setup == "sma"), now


def cmd_check(a):
    cfg = read_config(a.config)
    opts = _opts(a, cfg)
    sym = a.symbol.upper()
    chart, now = _load(a, sym, parse_now(a.now) if a.now else None)
    res = evaluate(chart, now, **opts)
    if a.write:
        write_json(a.write, entry_doc(res, now))
    if a.json:
        print(json.dumps(public(res), indent=2))
    else:
        for line in describe(res):
            print(line)
        if a.write:
            print("Wrote %s (status %s)." % (a.write, res["status"]))
    return 0 if res["status"] == "triggered" else 1


def cmd_watch(a):
    cfg = read_config(a.config)
    opts = _opts(a, cfg)
    sym = a.symbol.upper()
    if a.every <= 0:
        raise EntryError("--every must be above 0 seconds")
    start = parse_now(a.now) if a.now else None
    if a.offline or start is not None:
        if start is None:
            start = _load(a, sym, None)[1]
        clock = SimClock(start)
        now_fn, sleep_fn = clock.now, clock.sleep
    else:
        now_fn, sleep_fn = utc_now, _sleep
    real_today = to_eastern(utc_now()).date()

    def provider(now):
        return get_chart(sym, a.interval, to_eastern(now).date(), a.offline, real_today, warmup=a.setup == "sma")

    until = None
    if a.until:
        t = parse_hhmm(a.until, "--until")
        until = datetime.datetime.combine(to_eastern(now_fn()).date(), t)

    def on_trigger(res, now):
        write_json(a.out, entry_doc(res, now))
        print("Wrote %s." % a.out, flush=True)

    def emit(line):
        print(line, flush=True)

    code, _ = watch_loop(provider, now_fn, sleep_fn, emit, opts, every=a.every, until=until,
                         on_trigger=on_trigger)
    return code


def cmd_watchlist(a):
    cfg = read_config(a.config)
    opts = _opts(a, cfg)
    if not os.path.exists(a.watchlist):
        raise EntryError("no watchlist at %s: run /trader-scanner first (it writes the hits there)" % a.watchlist)
    try:
        with open(a.watchlist, encoding="utf-8") as fh:
            doc = json.load(fh)
    except ValueError as e:
        raise EntryError("%s is not valid JSON: %s" % (a.watchlist, e))
    hits = [h for h in (doc.get("hits") or []) if isinstance(h, dict) and h.get("symbol")]
    if not hits:
        raise EntryError("no hits in %s: the scanner found nothing to watch" % a.watchlist)
    if a.offline and not os.path.isdir(a.offline):
        raise EntryError("watchlist --offline wants a folder of <TICKER>.json files")
    now = parse_now(a.now) if a.now else None
    rows = []
    for i, h in enumerate(hits):
        sym = str(h["symbol"]).upper()
        o = dict(opts)
        if a.setup == "level" and o["level"] is None:
            o["level"] = h.get("level")
        try:
            if a.setup == "level" and o["level"] is None:
                raise EntryError("needs a level: --level PRICE or a \"level\" in the watchlist")
            if i and not a.offline:
                _sleep(PAUSE)
            chart, when = _load(a, sym, now)
            rows.append((sym, evaluate(chart, when, **o), None))
        except EntryError as e:
            rows.append((sym, None, str(e)))
    if a.json:
        print(json.dumps([{"symbol": s, "result": public(r) if r else None, "error": e} for s, r, e in rows], indent=2))
    else:
        print("%-6s  %-9s  %-8s  %-8s  %-9s  %-9s  %s" % ("SYMBOL", "STATUS", "TIME", "PRICE", "LEVEL", "LAST", "VS LEVEL"))
        for s, r, e in rows:
            if e:
                print("%-6s  error: %s" % (s, e))
                continue
            t = r.get("trigger") or {}
            last = r.get("last") or {}
            status = SHORT.get(r["phase"], r["status"]) if r["status"] != "triggered" else "triggered"
            print("%-6s  %-9s  %-8s  %-8s  %-9s  %-9s  %s" % (
                s, status[:9], t.get("time") or "-", ("$%.2f" % t["price"]) if t else "-",
                ("$%.2f" % r["level"]) if r.get("level") is not None else "-",
                ("$%.2f" % last["close"]) if last else "-",
                ("%+.2f%%" % last["vs_level_pct"]) if last.get("vs_level_pct") is not None else "-"))
        n = sum(1 for _, r, _ in rows if r and r["status"] == "triggered")
        print("%d of %d triggered. Pick one, then: entry.py check <TICKER> --write, and /trader-exit." % (n, len(rows)))
        print("Free Yahoo bars, unofficial and can lag. Nothing was placed.")
    return 0 if any(r and r["status"] == "triggered" for _, r, _ in rows) else 1


RANK = {"fresh": 0, "waiting": 1, "stale": 2, "broken": 3, "expired": 4, "no-data": 5}


def compare_rows(chart, now, cfg, level=None, or_minutes=15, interval="5m", min_volume_x=None,
                 fast=9, slow=20, min_gap_pct=0.05, pullback_pct=0.10, fresh=10):
    """Every setup on the same bars, sorted most actionable first. A row's state:
    fresh (triggered within `fresh` minutes, never traded down to its stop since),
    waiting, stale (triggered earlier, never traded down to its stop since), broken
    (a bar since the trigger traded at or under the stop: a stop order would have
    filled), expired or no-data."""
    setups = ["orb", "vwap", "sma", "fvg", "pullback"] + (["level"] if level is not None else [])
    rows = []
    for s in setups:
        res = evaluate(chart, now, setup=s, or_minutes=or_minutes, interval=interval, min_volume_x=min_volume_x,
                       cfg=cfg, fast=fast, slow=slow, min_gap_pct=min_gap_pct, pullback_pct=pullback_pct,
                       level=level if s in ("level",) else None)
        orr = res.get("opening_range")
        stop, label = res.get("stop_ref"), res.get("stop_ref_label")
        if s == "orb" and orr and orr.get("complete"):
            stop, label = r2((orr["high"] + orr["low"]) / 2.0), "the opening-range midpoint"
        last = (res.get("last") or {}).get("close")
        t = res.get("trigger")
        hit = None   # the first bar after the trigger that traded at or under the stop: a stop order fills there
        if t and stop is not None:
            hit = next((b for b in res["_bars"] if b["slot"] > t["bar_index"] and b["l"] <= stop), None)
        if res["status"] == "triggered":
            if hit is not None or (stop is not None and last is not None and last <= stop):
                state = "broken"
            elif res.get("minutes_since", 0) <= fresh:
                state = "fresh"
            else:
                state = "stale"
        elif res["status"] == "waiting" and res["phase"] in ("open", "forming"):
            state = "waiting"
        else:
            state = res["status"] if res["status"] in RANK else "no-data"
        risk = r2(last - stop) if (state != "broken" and stop is not None and last is not None and last > stop) else None
        vs = (res.get("last") or {}).get("vs_level_pct")
        dist = res.get("distance_pct") if res.get("distance_pct") is not None else (abs(vs) if vs is not None else None)
        needs = res.get("needs") or ("a close above $%.2f" % res["level"] if res.get("level") is not None else None)
        rows.append({"setup": s, "name": setup_name(res), "state": state, "status": res["status"],
                     "trigger_time": t["time"] if t else None, "trigger_price": t["price"] if t else None,
                     "minutes_since": res.get("minutes_since") if t else None, "last": last,
                     "level": res.get("level"), "vs_level_pct": (res.get("last") or {}).get("vs_level_pct"),
                     "stop_ref": stop, "stop_label": label, "risk_now": risk,
                     "risk_now_pct": r2(100.0 * risk / last) if risk else None, "reason": res.get("reason"),
                     "distance_pct": r2(dist) if state == "waiting" and dist is not None else None,
                     "needs": needs if state == "waiting" else None,
                     "too_tight": bool(risk) and 100.0 * risk / last < 0.05,
                     "stopped_at": ampm(hit["end"]) if hit else None, "stopped_low": r2(hit["l"]) if hit else None,
                     "_res": res})

    rows.sort(key=_row_key)
    return rows


def _row_key(r):
    """fresh first (newest first), then waiting (closest to firing first), then the rest."""
    near = r["distance_pct"] if r.get("distance_pct") is not None else 999.0
    return (RANK.get(r["state"], 9), near if r["state"] == "waiting" else (r["minutes_since"] or 0))


def _compare_symbols(a):
    if a.symbol and (a.watchlist or a.symbols):
        raise EntryError("give one ticker, or --watchlist / --symbols, not both")
    if a.symbol:
        return [a.symbol.upper()]
    if a.symbols:
        out = [s.strip().upper() for s in re.split(r"[,\s]+", a.symbols) if s.strip()]
    else:
        path = a.watchlist or "trader/watchlist.json"
        if not os.path.exists(path):
            raise EntryError("no watchlist at %s: run /trader-scanner first, or pass a ticker" % path)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if text.lstrip().startswith(("{", "[")):
            try:
                doc = json.loads(text)
            except ValueError as e:
                raise EntryError("%s is not valid JSON: %s" % (path, e))
            items = doc.get("hits", []) if isinstance(doc, dict) else doc
            out = [str(x.get("symbol") if isinstance(x, dict) else x).upper() for x in items if x]
        else:
            out = [ln.split("|")[0].strip().upper() for ln in text.splitlines()
                   if ln.strip() and not ln.strip().startswith("#")]
    seen = []
    for s in out:
        if s and s not in seen:
            seen.append(s)
    if not seen:
        raise EntryError("no tickers to compare")
    return seen


def cmd_compare_many(a, syms, cfg):
    """compare over a list: every setup on every ticker, keeping the states asked
    for (fresh and waiting by default) and waiting rows within --near percent."""
    states = [s.strip() for s in (a.states or "fresh,waiting").split(",") if s.strip()]
    bad = [s for s in states if s not in RANK]
    if bad:
        raise EntryError("--states takes %s (got %s)" % (", ".join(RANK), ", ".join(bad)))
    if a.offline and not os.path.isdir(a.offline):
        raise EntryError("compare over a list with --offline wants a folder of <TICKER>.json files")
    now0 = parse_now(a.now) if a.now else None
    real_today = to_eastern(utc_now()).date()
    keep, errors, scanned = [], [], 0
    for i, sym in enumerate(syms):
        try:
            if i and not a.offline:
                _sleep(PAUSE)
            if a.offline and now0 is None:
                chart = get_chart(sym, a.interval, offline=a.offline)
                now = utc_of(chart["data_time"]) if chart.get("data_time") else utc_now()
            else:
                now = now0 or utc_now()
                chart = get_chart(sym, a.interval, to_eastern(now).date(), a.offline, real_today, warmup=True)
            rows = compare_rows(chart, now, cfg, level=a.level, or_minutes=a.or_minutes, interval=a.interval,
                                min_volume_x=a.min_volume_x, fast=a.fast, slow=a.slow, min_gap_pct=a.min_gap_pct,
                                pullback_pct=a.pullback_pct, fresh=a.fresh)
            scanned += 1
        except EntryError as e:
            errors.append((sym, str(e)))
            continue
        for r in rows:
            if r["state"] not in states:
                continue
            if r["state"] == "waiting" and a.near is not None and (
                    r["distance_pct"] is None or r["distance_pct"] > a.near):
                continue
            r["symbol"] = sym
            keep.append(r)
        if not a.json and not a.quiet and (i + 1) % 25 == 0:
            print("  %d of %d tickers checked..." % (i + 1, len(syms)), file=sys.stderr, flush=True)

    keep.sort(key=_row_key)
    when = to_eastern(now0 or utc_now()).strftime("%Y-%m-%d %H:%M")
    if a.write:
        fresh = next((r for r in keep if r["state"] == "fresh" and not r["too_tight"]), None)
        if fresh:
            write_json(a.write, entry_doc(fresh["_res"], now0 or utc_now()))
    if a.json:
        print(json.dumps({"now": when, "tickers": len(syms), "checked": scanned, "states": states, "near_pct": a.near,
                          "rows": [{k: v for k, v in r.items() if not k.startswith("_")} for r in keep],
                          "errors": [{"symbol": s, "error": e} for s, e in errors]}, indent=2))
        return 0 if keep else 1
    print("Every setup on %d of %d tickers, %s ET, 5-minute bars (Yahoo, free, can lag)." % (scanned, len(syms), when))
    print("Kept: %s%s. Fresh = triggered in the last %d minutes, stop never touched since." % (
        " and ".join(states), (", waiting only within %.2f%% of its level" % a.near) if a.near is not None and
        "waiting" in states else "", a.fresh))
    print("")
    print("%-6s %-9s %-8s %-9s %-9s %-9s %-9s %-15s %s" % ("SYMBOL", "SETUP", "STATE", "TRIGGER", "AT", "LAST",
                                                          "STOP", "RISK NOW", "NOTE"))
    for r in keep[:a.show]:
        risk = ("$%.2f %.2f%%" % (r["risk_now"], r["risk_now_pct"])) if r["risk_now"] else "-"
        if r["state"] == "fresh":
            where = "stop: %s" % r["stop_label"]
            if r["too_tight"]:
                where = "TOO TIGHT: risk under 0.05%% of the price, /trader-exit refuses it (%s)" % r["stop_label"]
        elif r["state"] == "waiting":
            where = "%.2f%% away; needs %s" % (r["distance_pct"], r["needs"]) if r["distance_pct"] is not None and \
                r["needs"] else (r["reason"] or "")
        else:
            where = r["reason"] or ""
        print("%-6s %-9s %-8s %-9s %-9s %-9s %-9s %-15s %s" % (
            r["symbol"], r["setup"], r["state"], r["trigger_time"] or "-",
            ("$%.2f" % r["trigger_price"]) if r["trigger_price"] else "-",
            ("$%.2f" % r["last"]) if r["last"] is not None else "-",
            ("$%.2f" % r["stop_ref"]) if r["stop_ref"] is not None else "-", risk, where))
    if len(keep) > a.show:
        print("... and %d more (--show N, or --json for all)." % (len(keep) - a.show))
    if not keep:
        print("(none)")
    for s, e in errors:
        print("%s: could not check (%s)" % (s, e))
    print("")
    n_fresh = sum(1 for r in keep if r["state"] == "fresh")
    print("%d fresh, %d waiting. Pick one, then: entry.py check TICKER --setup SETUP --write, and /trader-exit." % (
        n_fresh, sum(1 for r in keep if r["state"] == "waiting")))
    wrote = next((r for r in keep if r["state"] == "fresh" and not r["too_tight"]), None)
    if a.write and wrote:
        print("Wrote the freshest usable signal (%s %s) to %s." % (wrote["symbol"], wrote["setup"], a.write))
    print("A list of signals, not a list of buys. Nothing was placed.")
    return 0 if keep else 1


def cmd_compare(a):
    cfg = read_config(a.config)
    if a.side in ("sell", "short"):
        raise EntryError("v2 plans longs only: no short entries.")
    if a.fast < 1 or a.fast >= a.slow:
        raise EntryError("--fast must be at least 1 and under --slow")
    syms = _compare_symbols(a)
    if len(syms) > 1 or a.watchlist or a.symbols:
        return cmd_compare_many(a, syms, cfg)
    sym = syms[0]
    now = parse_now(a.now) if a.now else None
    real_today = to_eastern(utc_now()).date()
    if a.offline and now is None:
        chart = get_chart(sym, a.interval, offline=a.offline)
        now = utc_of(chart["data_time"]) if chart.get("data_time") else utc_now()
    else:
        now = now or utc_now()
        chart = get_chart(sym, a.interval, to_eastern(now).date(), a.offline, real_today, warmup=True)
    rows = compare_rows(chart, now, cfg, level=a.level, or_minutes=a.or_minutes, interval=a.interval,
                        min_volume_x=a.min_volume_x, fast=a.fast, slow=a.slow, min_gap_pct=a.min_gap_pct,
                        pullback_pct=a.pullback_pct, fresh=a.fresh)
    best = next((r for r in rows if r["state"] == "fresh" and not r["too_tight"]), None)
    if a.write and best:
        write_json(a.write, entry_doc(best["_res"], now))
    if a.json:
        print(json.dumps({"symbol": sym, "now": to_eastern(now).strftime("%Y-%m-%d %H:%M:%S"), "fresh_minutes": a.fresh,
                          "rows": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows],
                          "best": best["setup"] if best else None}, indent=2))
        return 0 if best else 1
    head = describe(rows[0]["_res"])[0].split("  ")
    print("%s  %s  every setup on %s bars (Yahoo, free, can lag)" % (
        sym, head[1] if len(head) > 1 else "", "5-minute" if a.interval == "5m" else "1-minute"))
    last = next((r["last"] for r in rows if r["last"] is not None), None)
    if last is not None:
        print("Last close $%.2f. Fresh = triggered in the last %d minutes and never traded down to its stop since. "
              "Risk now = last close minus the stop." % (last, a.fresh))
    print("")
    print("%-9s %-8s %-9s %-9s %-7s %-9s %-15s %s" % ("SETUP", "STATE", "TRIGGER", "AT", "AGO", "STOP", "RISK NOW",
                                                     "WHERE IT STANDS"))
    for r in rows:
        ago = ("%dm" % r["minutes_since"]) if r["minutes_since"] is not None else "-"
        risk = ("$%.2f %.2f%%" % (r["risk_now"], r["risk_now_pct"])) if r["risk_now"] else "-"
        if r["state"] == "waiting" or not r["trigger_time"]:
            where = r["reason"] or ""
        elif r["state"] == "broken" and r["stopped_at"]:
            where = "stopped out: the bar ending %s traded down to $%.2f" % (r["stopped_at"], r["stopped_low"])
        elif r["state"] == "broken":
            where = "last close $%.2f is at or under the stop: the signal failed" % r["last"]
        else:
            where = "stop: %s" % (r["stop_label"] or "-")
        print("%-9s %-8s %-9s %-9s %-7s %-9s %-15s %s" % (
            r["setup"], r["state"], r["trigger_time"] or "-",
            ("$%.2f" % r["trigger_price"]) if r["trigger_price"] else "-", ago,
            ("$%.2f" % r["stop_ref"]) if r["stop_ref"] is not None else "-", risk, where))
    print("")
    if best:
        print("Freshest signal: %s, %s at $%.2f, stop $%.2f (%s), $%.2f a share at risk from the last close." % (
            best["name"], best["trigger_time"], best["trigger_price"], best["stop_ref"], best["stop_label"],
            best["risk_now"]))
        if a.write:
            print("Wrote %s. Next: /trader-exit (exit.py plan --from %s)." % (a.write, a.write))
        else:
            print("Save it with --write, then /trader-exit.")
    else:
        w = next((r for r in rows if r["state"] == "waiting"), None)
        print("Nothing fresh." + (" Closest to firing: %s (%s)." % (w["name"], w["reason"]) if w else ""))
    print("A signal is information, not a recommendation. Nothing was placed.")
    return 0 if best else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Entry Timer (trader-entry): watches a setup bar by bar.")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--setup", choices=list(SETUPS), default="orb")
        p.add_argument("--or-minutes", type=int, default=15, help="opening range length (default 15)")
        p.add_argument("--interval", choices=["5m", "1m"], default="5m")
        p.add_argument("--level", type=float,
                       help="the price to close above (--setup level), or the breakout level (--setup pullback)")
        p.add_argument("--fast", type=int, default=9, help="sma: the fast average, in bars (default 9)")
        p.add_argument("--slow", type=int, default=20, help="sma: the slow average, in bars (default 20)")
        p.add_argument("--min-gap-pct", type=float, default=0.05,
                       help="fvg: the smallest gap, as a percent of the price (default 0.05)")
        p.add_argument("--pullback-pct", type=float, default=0.10,
                       help="pullback: how close to the level the low must come, in percent (default 0.10)")
        p.add_argument("--min-volume-x", type=float, help="trigger bar volume vs the range bars' average")
        p.add_argument("--side", default="buy", choices=["buy", "long", "sell", "short"], help="v2: buy only")
        p.add_argument("--now", help='pretend it is this New York time, e.g. "2026-10-19 10:15"')
        p.add_argument("--offline", metavar="PATH", help="saved Yahoo chart JSON (.json/.json.gz) or a folder")
        p.add_argument("--config", default="trader/config.json")

    p = sub.add_parser("check", help="the setup's status right now")
    p.add_argument("symbol")
    common(p)
    p.add_argument("--write", nargs="?", const="trader/entry.json", metavar="PATH",
                   help="save the result (default trader/entry.json)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("watch", help="poll bar by bar until it triggers or expires")
    p.add_argument("symbol")
    common(p)
    p.add_argument("--every", type=float, default=30, help="seconds between polls while Yahoo is behind")
    p.add_argument("--until", help="stop at this New York time (HH:MM)")
    p.add_argument("--out", default="trader/entry.json", help="where a trigger is written")
    p = sub.add_parser("watchlist", help="check every hit in trader/watchlist.json")
    common(p)
    p.add_argument("--watchlist", default="trader/watchlist.json")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("compare", help="every setup on one ticker (or a watchlist), most actionable first")
    p.add_argument("symbol", nargs="?")
    common(p)
    p.add_argument("--watchlist", nargs="?", const="trader/watchlist.json", metavar="PATH",
                   help="every ticker in a watchlist.json or a text list (default trader/watchlist.json)")
    p.add_argument("--symbols", help="comma-separated tickers")
    p.add_argument("--states", help="with a list: states to keep (default fresh,waiting)")
    p.add_argument("--near", type=float, default=0.5,
                   help="with a list: keep a waiting row only within this percent of its level (default 0.5)")
    p.add_argument("--show", type=int, default=50, help="with a list: rows to print (default 50)")
    p.add_argument("--quiet", action="store_true", help="no progress lines")
    p.add_argument("--fresh", type=int, default=10, help="minutes a trigger counts as fresh (default 10)")
    p.add_argument("--write", nargs="?", const="trader/entry.json", metavar="PATH",
                   help="save the freshest signal (default trader/entry.json)")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"check": cmd_check, "watch": cmd_watch, "watchlist": cmd_watchlist,
                "compare": cmd_compare}[a.cmd](a)
    except EntryError as e:
        print("entry.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("entry.py: stopped.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
