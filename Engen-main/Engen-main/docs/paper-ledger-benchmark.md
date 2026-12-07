# Paper ledger benchmark — local receipt-to-ledger window

Date: 2026-12-06. Paper/demo only. No network, no RPC, no real trades.

## What was measured (window definition)

- **Measured component:** `PaperTrader.process()` in `engine/paper_trader.py`
  (the `PaperSimulator.execute_order()` path was not driven by this script).
- **t0:** `process()` is entered with a fully parsed transaction result
  already in memory (signature, trade signal, token-balance changes are
  synthetic literals built before timing starts). Amounts/prices are
  therefore injected — no price lookup, RPC call, or HTTP request happens
  inside the timed window.
- **t1:** `process()` returns, which is after `_persist_trade()`'s SQLite
  transaction has committed (the `with connection:` block has exited and
  the connection has been closed).
- **Driver:** `tools/benchmark_paper_ledger.py` — disposable temporary
  SQLite database, N = 2000 unique BUY fills, each spending exactly
  1 USDC, timed with the existing `engine.latency.LatencyRecorder`
  (stage `paper_trader.process_persist`, nearest-rank percentiles).
  The script first runs 200 warm-up fills against a separate throwaway
  database; warm-up fills are not recorded.
- **Hardware/environment:** this VM only — Linux x86_64, AMD EPYC 9D25,
  Python 3.12.3, temporary directory on the VM's local disk. Numbers from
  another machine are not comparable.

## The change that was tested — and rejected

An earlier commit on this branch changed `_connect()` in
`engine/paper_trader.py` and `engine/paper_simulator.py` to apply on every
connection:

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=10000;
```

A follow-up variant moved `PRAGMA journal_mode=WAL` into initialization
only (it is persistent per database file — verified by probe: a fresh
database still reports `journal_mode=wal`, and connections report
`synchronous=1` (NORMAL) and `busy_timeout=10000`), keeping only
`synchronous=NORMAL` and `busy_timeout=10000` per connection, on the
hypothesis that the per-connect `journal_mode` round-trip caused the
median regression.

**Both variants were measured and both regressed the median (see
Results). The pragma changes have therefore been reverted entirely:**
`_connect()` in both files is back to the original bare
`sqlite3.connect(...)` (default journal mode DELETE, `synchronous=FULL`,
no explicit `busy_timeout`). What remains on this branch from this work
is the benchmark script (now with a warm-up phase) and this document.

### Durability trade-off that was evaluated (no longer in effect)

`synchronous=NORMAL` weakens durability compared with the default
`FULL`: with NORMAL under WAL, the most recent committed transaction can
be lost if the **operating system crashes or power is lost**; a mere
process crash does not lose committed transactions. For a paper/demo
ledger that trade-off would have been acceptable, but it must be stated
plainly wherever NORMAL is proposed. Since the change was rejected on
performance evidence, the current code keeps the default
`synchronous=FULL` and this trade-off does not apply.

## Results

### Session 1 — original worker session (NOT interleaved; superseded)

The first session ran all "before" runs and all "after" runs in separate
blocks. It appeared to show a tail improvement (p99 ~1.8–2.2 ms →
~0.83 ms, max ~5.1–5.3 ms → ~2.8–3.3 ms) alongside a worse median
(p50 0.245–0.295 ms → 0.398–0.406 ms). Because the runs were not
interleaved, session-level drift cannot be separated from the code
change in these numbers. **They are kept here for the record only and
should not be cited as evidence of an improvement.**

### Session 2 — independent review session (R3, interleaved A/B)

An independent reviewer re-ran the benchmark interleaved (base and
pragma-fixed code alternating in one session). In every round the
fixed code was **worse**: p50 0.414–0.437 ms vs base 0.240–0.272 ms
(~55–70% worse), p95 also worse in every round, and the fixed code
produced max spikes of 21–45 ms, consistent with WAL checkpoint stalls
when a connection closes. The reviewer concluded the Session-1 tail
improvement was session noise. The code change itself was verified
correct and test-safe (27/27 tests reproduced, pragmas verified, no
connection bypass, benchmark genuinely measures real fills).

### Session 3 — Round-3 session (interleaved A/B, warm-up, N = 2000)

Five interleaved rounds in one session, alternating which variant ran
first. "Fixed" here is the follow-up variant (WAL set at initialization
only; `synchronous=NORMAL` + `busy_timeout=10000` per connection).
"Base" is the unmodified code from the main worktree, driven by the
identical benchmark script (with warm-up). Milliseconds:

| Round | Variant | mean | p50 | p95 | p99 | max |
|-------|---------|------|-----|-----|-----|-----|
| 1 | base  | 0.354 | 0.273 | 0.594 | 1.364 | 4.339 |
| 1 | fixed | 0.540 | 0.429 | 0.944 | 2.241 | 7.108 |
| 2 | fixed | 0.431 | 0.394 | 0.704 | 0.895 | 1.625 |
| 2 | base  | 0.398 | 0.297 | 0.796 | 1.371 | 7.239 |
| 3 | base  | 0.354 | 0.281 | 0.715 | 1.270 | 4.380 |
| 3 | fixed | 0.608 | 0.475 | 1.098 | 2.116 | 19.061 |
| 4 | fixed | 0.475 | 0.418 | 0.775 | 1.102 | 4.376 |
| 4 | base  | 0.254 | 0.234 | 0.341 | 0.543 | 3.823 |
| 5 | base  | 0.253 | 0.239 | 0.322 | 0.431 | 0.907 |
| 5 | fixed | 0.399 | 0.391 | 0.470 | 0.551 | 1.439 |

### Honest reading of these numbers

- **SQLite pragma tuning (WAL + synchronous=NORMAL + busy_timeout) was
  tested and rejected on evidence.** In Session 3 the fixed variant's
  p50 was worse than base in **5 of 5** rounds (0.391–0.475 ms vs
  0.234–0.297 ms) and its p95 was worse in **4 of 5** rounds; the mean
  was worse in 5 of 5. Removing the per-connect `journal_mode=WAL`
  round-trip did not remove the regression. This matches the independent
  review session's result for the original variant. Per the pre-agreed
  decision rule, the `_connect()` pragma changes were reverted in full.
- **The 5 ms target is met with large headroom either way.** Both
  versions are far under the 5 ms local target at p95 and p99 in every
  interleaved run (worst observed p99 = 2.241 ms). The practical stakes
  of this micro-optimisation were always low; the base code's local
  persist window is already ~0.25 ms at the median.
- Occasional max spikes occur in both variants (base max up to
  7.239 ms, fixed up to 19.061 ms in Session 3; the reviewer saw
  21–45 ms spikes with WAL in Session 2). Single-sample maxima on a
  shared VM are noisy and are reported, not hidden — but they are not
  the basis of the decision; the consistent p50/p95 regression is.
- A post-revert sanity run of the final script against the reverted
  code gave mean 0.337 ms, p50 0.260 ms, p95 0.654 ms, p99 1.336 ms,
  max 5.659 ms (N = 2000, 200 warm-up fills excluded) — in line with the
  base numbers above.

## Caveats — what this does NOT measure

- This measures **only the local window** defined above: in-memory signal
  validation plus one SQLite persist on this VM.
- It does **not** measure Solana RPC time, signature/transaction fetching,
  polling/detection delay, slot time, or confirmation time. No end-to-end
  or on-chain latency claim is made or implied.
- It does not measure the market-data fetch described below, which sits
  outside this window in the copy runner.

## RPC / network calls near the fill execution path (audit finding)

No restructuring was done; the findings are:

- `PaperTrader.process()` — no network at all. Amounts come from the
  already-parsed `token_balance_changes` in the input mapping.
- `PaperSimulator.execute_order(order_id, market_price, ...)` — no network.
  The price is **already passed in** as a `MarketPrice` argument (a clean
  injection), so there was nothing to move out of this method.
- `engine/paper_copy_runner.py::execute_pending_paper_orders()` — this is
  where the network call lives. `price_provider` defaults to
  `fetch_market_price` from `engine/market_data.py`, and it is called
  (line ~135) **before**, not inside, `simulator.execute_order(...)`
  (line ~149). `fetch_market_price` performs an HTTPS GET via
  `urllib.request.urlopen` to the DEX Screener token-pairs endpoint
  (`https://api.dexscreener.com/token-pairs/v1/solana/<mint>`, 8 s timeout).
  Consequences: in the overall copy-execution flow (but outside the local
  ledger window measured above), each pending order waits for one
  sequential HTTP fetch before its fill attempt, and a `None`/failed fetch
  leaves the order queued as `WAITING_FOR_MARKET_DATA`. It was left as-is:
  `execute_order` already receives the price by injection, and removing
  the runner's fetch would defeat the freshness/liquidity guards that the
  fetched snapshot feeds. (For SELL orders the runner also calls
  `simulator._persist(order)` before the price fetch — that is local
  SQLite only.)
- `engine/paper_monitor_runner.py::run_once()` — RPC happens earlier, in
  `monitor_wallet(...)` (signature/transaction fetching), before
  `trader.process(result)` is called per result. `DEFAULT_RPC_URL` is
  imported only as the CLI `--rpc-url` default. No RPC call is inside
  `PaperTrader.process()` itself.

## Tests

Run from the code root after the revert
(`python3 -m unittest engine.engine.engine.tests.<module>`):

| Module | Result |
|--------|--------|
| test_paper_trader | 11 tests, OK |
| test_paper_simulator_initial_balance | 4 tests, OK |
| test_paper_latency | 1 test, OK |
| test_latency | 7 tests, OK |
| test_monitor_latency | 2 tests, OK |
| test_transaction_latency | 2 tests, OK |
| test_paper_copy_runner | 20 tests, OK |
| test_phase8_pnl_simulation | 29 tests, OK |

Total: 76 tests, all OK.

## Reproduce

```bash
python3 tools/benchmark_paper_ledger.py --fills 2000
# 200 warm-up fills on a throwaway DB run first and are excluded;
# adjust with --warmup N (0 disables).
```
