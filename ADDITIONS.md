# Additions to the Day Trader skill pack

This file lists what was changed and added on top of the original pack
(commit `3d0f4ef`, "The Trader skill v2: 11 day-trading skills"). None of it
is committed yet. Every addition follows the original rules: standard-library
Python only, long side only, a signal counts only on a bar that has closed,
and nothing places an order.

## Summary

| Area | What changed |
| --- | --- |
| Entry timer (`trader-entry/entry.py`) | 4 new entry setups: VWAP reclaim, SMA crossover, fair value gap (FVG) retest, pullback to breakout. A new `compare` command that runs every setup on one ticker or a whole watchlist |
| Exit planner (`trader-exit/exit.py`) | New `setup` stop rule: uses the stop that comes with the entry signal. It is the default for the 4 new setups |
| Budget manager (`trader-budget/size.py`) | Knows the names of the new setups |
| Skill guides (`trader-entry/SKILL.md`, `trader-exit/SKILL.md`) | Document the new setups, the `compare` command and the `setup` stop, so `/trader-entry` and `/trader-exit` use them |
| Tests (`tests/test_signals.py`, new) | 32 tests on made-up price series |
| Local data (`trader/`, not code) | Your config, an S&P 500 ticker list, the latest scan |

## 1. New entry setups

Use them with `--setup` on `check`, `watch` and `watchlist`. Like the
opening-range breakout, each one fires once a day, only on a bar that has
closed, and only inside the entry window (9:45 AM to 3:30 PM by default). The
optional volume check (`--min-volume-x`) works with all of them.

Each new setup also saves a **stop reference**, the price that proves the
signal wrong, as `stop_ref` in `trader/entry.json`.

| Setup | Fires on the first closed bar that... | Stop reference | Options |
| --- | --- | --- | --- |
| `vwap` | closes above the session VWAP right after a bar that closed at or below it. VWAP is the volume-weighted average of (high + low + close) / 3 from 9:30 | the lowest low of the dip below VWAP | |
| `sma` | has the fast average of closes cross above the slow one (it was at or below on the bar before). The previous session's bars fill in the averages, so they are ready at the open (it asks Yahoo for 5 days of bars) | the lowest low of the last `--fast` bars | `--fast 9`, `--slow 20` |
| `fvg` | dips into a bullish fair value gap and closes back above its top. A gap: bar 1's high is below bar 3's low, three bars in a row. A bar that trades down to the gap's bottom fills it, and it stops counting | the gap's bottom | `--min-gap-pct 0.05` (smallest gap, % of price) |
| `pullback` | comes back near the breakout level and closes above it. First price must close above the opening-range high (or `--level`) and then close clear of the zone just above it, so a bar sitting on the level is not a pullback. A close back at or below the level is a failed breakout and resets it | the pullback bar's low, or the level if lower | `--pullback-pct 0.10` (zone size), `--level PRICE` |

Examples:

```
/trader-entry check SPY --setup fvg --write
/trader-entry watch SPY --setup vwap --until 15:30
python3 $HOME\.claude\skills\trader-entry\entry.py check SPY --setup sma --fast 9 --slow 20
```

The FVG and pullback rules are one definition each; traders define these
setups in different ways, and they can be changed.

## 2. The `compare` command

Runs every setup at once and lists them from most to least actionable. Each
row gets a state:

| State | Meaning |
| --- | --- |
| fresh | triggered in the last 10 minutes (`--fresh` to change), and no bar since has traded down to its stop |
| waiting | not triggered yet, sorted by how close it is to firing |
| stale | triggered earlier, stop never touched, but the entry price has moved |
| broken | a bar after the trigger traded at or below the stop, so a real stop order would have filled, even if price recovered |
| expired | no trigger before the entry cutoff |

**One ticker:** every setup side by side (orb, vwap, sma, fvg, pullback, plus
`level` when you give `--level`), with each stop and the risk per share from
the last close.

```
/trader-entry compare SPY
python3 $HOME\.claude\skills\trader-entry\entry.py compare SPY --level 725.82 --write
```

**A whole watchlist:** every setup on every ticker, keeping only fresh rows
and waiting rows close to firing. About 2 minutes for 170 tickers (one Yahoo
request each).

```
/trader-entry compare --watchlist
python3 $HOME\.claude\skills\trader-entry\entry.py compare --watchlist --near 0.25 --show 30
python3 $HOME\.claude\skills\trader-entry\entry.py compare --symbols SPY,QQQ,TSLA
```

| Option | What it does |
| --- | --- |
| `--watchlist [PATH]` | tickers from `trader/watchlist.json` (the scanner's output) or any text list |
| `--symbols A,B,C` | tickers typed in |
| `--states fresh,waiting` | which states to keep (default fresh and waiting) |
| `--near 0.5` | drop waiting rows more than this % from firing. Distance is price to the setup's level, except for sma, where it is the gap between the two averages |
| `--show 50` | rows to print |
| `--write` | save the freshest usable signal to `trader/entry.json` for `/trader-exit` |
| `--json` | every row as JSON |

Each waiting row says what it still **needs** (for example "a close above
VWAP $85.19" or "a dip into the gap $259.20 to $259.42 and a close above
$259.42"). A fresh row whose risk is under 0.05% of the price is marked
**TOO TIGHT**, because `/trader-exit` refuses a stop that close; `--write`
skips it. Exit code 0 means something matched, 1 means nothing did (not an
error).

## 3. Exit planner: the `setup` stop

`/trader-exit` reads `stop_ref` from `trader/entry.json`. For a vwap, sma, fvg
or pullback entry, the stop defaults to it. All the original stops
(`or-mid`, `or-low`, `price:X`, `pct:X`, `atr:K`) still work as overrides.

```
/trader-exit plan from trader/entry.json, target 1R --write
python3 $HOME\.claude\skills\trader-exit\exit.py plan --stop setup --target 1R --write
```

`--stop setup` without a stop reference (for example with `--symbol` and
`--entry`) is refused with the reason.

## 4. Smaller changes

- `trader-budget/size.py`: plain-English names for `level`, `vwap`, `sma`,
  `fvg` and `pullback` in its ticket text.
- `trader-entry/SKILL.md`: notes that a `level` check counts bars from the
  open, so a level the stock already closed above returns this morning's
  trigger at once. To wait for a new close, use a level it has not closed
  above today, such as the high of the day.

## 5. What did not change

- **The Time Machine's history check** (the same rule on the last 60
  sessions) still covers the opening-range breakout only. For the new setups,
  its 10,000 random replays work, and it says it skipped the history.
- **The scanner** does not search for the new setups. Use
  `compare --watchlist` on its output instead.
- **No short entries, no options.** Everything still plans long stock trades
  only.

## 6. Tests

`tests/test_signals.py` (new, 32 tests) builds small made-up price series in
the test itself and checks, for each setup, when it fires, when it must not,
and where its stop goes. It also covers the handoff from entry to exit,
watching bar by bar, and `compare` on one ticker and on a watchlist
(ranking, stale, broken after a stop hit, too-tight stops, `--write`).

```
python -m unittest discover -s tests
```

Result: 346 of 347 pass. The one failure, `test_root_matches_the_reel`,
checks that the repo root holds only the original folders. It fails because
of the local `trader/` and `.vscode/` folders and this file, not because of a
code problem.

## 7. Local setup on this machine (not code)

- The 11 skills are copied to `~/.claude/skills/`, with the updated entry,
  exit and budget skills. After changing the repo, copy the `trader-*`
  folders there again.
- `trader/config.json`: your limits ($500 budget, $400 max order, $25 max
  loss per trade, 2 trades a day), `"fractional": true`,
  `"allow_options": true`, and an SEC user agent for the analyst and news
  tools.
- `trader/sp500.txt`: the 503 S&P 500 tickers from
  github.com/datasets/s-and-p-500-companies, fetched 2026-12-08. Scan them
  with `scan.py orb --universe trader/sp500.txt --max-confirm 0`.

Not financial advice. A signal is information, not a recommendation. Paper
trade first.

## 8. The setup ranker (`trader-timemachine/rank_setups.py`, new)

One command for the whole chain: every fresh signal on a list of tickers
(`entry.py compare`), a plan for each (`exit.py plan`, the signal's own stop,
2R target), the Time Machine on each plan (10,000 replays to 15:55), then a
ranking by the edge: the target's share of the replays that hit one side,
minus the share that breaks even at the plan's R (33.3 % at 2R). Ties go to
the higher average R. `--write` saves trader/ranked.json.

```
python3 trader-timemachine/rank_setups.py --universe trader/sp500_tickers.txt --add SPY --top 10 --write
```

Volume check: each ranked row carries the trigger bar's RVOL (relative
volume: its volume over the same 5-minute slot's average in the last 20
sessions) and the DAY RVOL (the day so far against the same stretch). 1.2x
or more reads "confirmed", under 0.8x "thin". It is shown, not ranked on.
`--min-rvol X` leaves out rows under X before their replay, `--no-volume`
skips the check, `--volume-lookback N` changes the 20 sessions. The bars come
from the Time Machine's own fetch (`fetch_chart`, `parse_bars`), one request
a ticker, shared across that ticker's setups.

Bad volume bars: Yahoo's free 5-minute bars sometimes carry a volume 10x to
100x too big. A bar over 10x its session's median bar (the 9:30 bar excepted)
is now treated as a data error: it is left out of the baseline and of both
day sums, the row's volume gains `dropped` (how many were left out), and a bad
trigger bar is not read at all (the row says why). Before this, one such bar
made the day RVOL read 3x to 14x on a normal day.

Candle read (`trader-timemachine/candles.py`, new): from the same cached
bars, the trigger bar's candle shape, body and wick sizes, close location,
its relation to the bar before (inside, outside, engulfing) and the
structure of the last 6 bars. Each ranked row gains `candle` (the shape),
`candle_fit` (strong, mixed or weak for a long) and `candle_read` (the full
read); the report lists them under the table and names the weak ones. Shown,
not ranked on. `--no-candle` skips it. `python3 candles.py SPY` prints the
last 3 completed bars of the day.

`tests/test_rank.py` (39 tests) checks the edge, the ticker lists, the
ranking order, the left-out reasons, the report and the volume check
(trigger slot, bar and day RVOL, the lookback, `--min-rvol`, one fetch a
ticker, a failed fetch, bad bars left out, a bad trigger bar) and the candle read (shapes, engulfing, structure,
the fit, one fetch for volume and candle, the report), with a fake runner and a fake bar loader, so it
needs no network.

## The candle-close loop helpers

Two scripts and a write-up for running a check after every 5-minute bar
closes, built and used on a full SPY session (Fri Dec 11, 2026):

- `trader-timemachine/poc.py`: the day's volume profile from Yahoo's 1-minute
  bars. Prints the POC (point of control, the busiest price), the value area
  (the 70% of volume around it) and the three busiest bins, so a tie between
  two prices shows. Bars over 20x the median minute are dropped as data errors.
  `python3 poc.py SPY NVDA`.
- `trader-timemachine/watch.py`: the last 3 completed 5-minute bars with their
  volume and RVOL, the day RVOL, and the bar still forming. Bad bars (same rule
  as the ranker) are marked BAD DATA and left out. `python3 watch.py SPY`.
- `trader-timemachine/LOOP.md`: how to schedule the check (one single-run job
  for each check time, not a chain or a recurring job), the steps of one
  check, the POC rules, and what the test day showed.

`tests/test_loop.py` (10 tests) checks the bin size, how volume is spread over
the bins, the POC, the value area, the outlier rule, the bad-bar rule, the
baseline and the printed lines, offline.

