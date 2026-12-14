# The candle-close loop

A check run once every 5 minutes, a minute after each 5-minute bar closes
(9:36, 9:41 ... 3:31 New York time). Each check reads the bar that just closed,
checks every open signal and plans any fresh trigger. Nothing is ever placed.

`PACK` below is the folder that holds this pack (the one with `trader-entry`,
`trader-news` and `trader-timemachine` in it). `STATE` is a notes file the loop
keeps for the day: the user's trades, the levels, the signal log, the setups and
the news.

## Scheduling it

Set one single-run job for each check time, all at the start of the session,
rather than one recurring job or a chain where each check sets the next:

- A recurring job may run a fixed number of minutes late (`:03` instead of `:01`).
- In a chain, one missed check stops every check after it.
- Single-run jobs fire on the minute, and each one stands on its own.

A check starts only when Claude is idle, so a message sent at a check time
delays that check until Claude has answered it.

## One check

1. Read `STATE`. Add any trade the user reported since the last check.
2. Run:
   ```
   python3 PACK/trader-entry/entry.py compare --symbols SPY
   python3 PACK/trader-news/news.py --tickers SPY --hours 6 --no-sec
   python3 PACK/trader-timemachine/watch.py SPY
   python3 PACK/trader-timemachine/poc.py SPY
   python3 PACK/trader-timemachine/candles.py SPY
   ```
3. Report: the last price; the POC (point of control) and the distance from it;
   the value area; the just-closed bar's RVOL (relative volume) and the day's;
   the bar's candle type, body, wicks, close location, size against the day's
   average bar, relation to the bar before, who won it; and the price-action
   pattern against the levels. Scanner VWAP and SMA signals are indicator
   signals: say so.
4. Check every open signal: target hit, stop hit, or open. On a fresh trigger,
   give it the next letter and plan it:
   - Calls: `entry.py check SPY --setup SETUP --write`, then
     `exit.py plan --symbol SPY --entry E --setup SETUP --stop price:S --target 2R --write`.
   - Puts: a manual entry, a stop above the trigger bar (or the nearest lower
     high when that bar is too tight to survive the spread), and a 2R target.
   - Then run the Time Machine:
     `timemachine.py run --symbol SPY --side buy|sell --entry E --stop S --target T --entry-time HH:MM --until 15:55`,
     where `--entry-time` is the trigger bar's close.
   - Give the block: Trade type (call or put), Trigger, Target, SL, Confidence.
     A trigger bar RVOL of 1.2x or more raises the Confidence a step; under
     0.8x lowers it a step.
5. Rewrite `STATE`. After about 3:15 say that a 2R target has little time left.
   The last check (3:31) also gives the day's wrap-up.

## POC rules

- Price above the POC: buyers in control. Below: sellers in control.
- A trigger away from the POC, in the direction of control, is the stronger kind.
- A trigger into the POC, or inside a balance area around it, is weaker.

## What a test day showed (Fri Dec 11, 2026, SPY)

Out of 16 closed signals, 7 hit +2R and 9 lost −1R, for a net of +5R.

- Breaks away from the POC in the direction of control won: four morning calls
  above it and two afternoon puts below it.
- All three calls fired inside the midday balance at the POC lost. The Time
  Machine gave them 27% to 28%.
- A first close through a level that had coiled for an hour reversed on the
  next bar. A retest that holds is safer.
- Signals the Time Machine put under 30% mostly lost.
