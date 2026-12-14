# Current-Head Python/Rust Path Inventory

- Repository: `santosreemangal-lgtm/Engen`
- Canonical base branch: `rewrite/rust-backend-20261109`
- Canonical base SHA: `b0df77d2775e4b4280442cf35ea64f40c4292d6b`
- Canonical Git tree SHA: `44b4de79da19954c4026bac3c9f9b136f9b739b0`
- Inventory date: 2026-12-14
- Method: GitHub Git Trees API, recursive tree, `truncated=false`.
- Scope: path inventory only. This is **not** a semantic parity audit.

## Enumeration result

The recursive tree returned 148 blobs. It contains 21 Rust files under `Engen-main/Engen-main/rust-engine/src` (19 domain modules plus `lib.rs` and `main.rs`) and 3 Rust integration-test files under `rust-engine/tests`.

The production-path filter below retains Python source paths outside test directories and excludes `__init__.py` and test-named files. It yields 38 paths: 31 nested application/tool paths and 7 repository-root entry/wrapper paths. Tool scripts are included as production-adjacent operational paths and must be individually classified before the final 99%-Rust acceptance decision.

## Exact Python path inventory

| # | Python path | Same-stem Rust candidate | Path-level observation |
|---:|---|---|---|
| 1 | `Engen-main/Engen-main/dashboard/__main__.py` | — | Dashboard entrypoint; no same-stem Rust source |
| 2 | `Engen-main/Engen-main/dashboard/monitor_bridge.py` | — | Dashboard bridge; no same-stem Rust source |
| 3 | `Engen-main/Engen-main/dashboard/monitor_service.py` | `rust-engine/src/monitor_service.rs` | Candidate only; behavior not compared |
| 4 | `Engen-main/Engen-main/dashboard/server.py` | — | HTTP/dashboard server; no same-stem Rust source |
| 5 | `Engen-main/Engen-main/dashboard/server_with_pending.py` | — | Alternate dashboard server; no same-stem Rust source |
| 6 | `Engen-main/Engen-main/engine/apply_source_freshness.py` | `rust-engine/src/source_freshness.rs` | Candidate only; behavior not compared |
| 7 | `Engen-main/Engen-main/engine/config.py` | `rust-engine/src/config.rs` | Candidate only; behavior not compared |
| 8 | `Engen-main/Engen-main/engine/health.py` | — | No same-stem Rust source |
| 9 | `Engen-main/Engen-main/engine/latency.py` | `rust-engine/src/latency.rs` | Candidate only; behavior not compared |
| 10 | `Engen-main/Engen-main/engine/logger.py` | — | No same-stem Rust source |
| 11 | `Engen-main/Engen-main/engine/market_data.py` | `rust-engine/src/market_data.rs` | Candidate only; behavior not compared |
| 12 | `Engen-main/Engen-main/engine/monitor_runner.py` | `rust-engine/src/monitor_scheduler.rs` | Possible conceptual relation; not established |
| 13 | `Engen-main/Engen-main/engine/paper_copy_runner.py` | `rust-engine/src/paper_copy_runner.rs` | Candidate only; behavior not compared |
| 14 | `Engen-main/Engen-main/engine/paper_monitor_runner.py` | — | No same-stem Rust source |
| 15 | `Engen-main/Engen-main/engine/paper_simulator.py` | `rust-engine/src/paper_simulator.rs` | Candidate only; behavior not compared |
| 16 | `Engen-main/Engen-main/engine/paper_trader.py` | — | No same-stem Rust source |
| 17 | `Engen-main/Engen-main/engine/paper_trading.py` | — | No same-stem Rust source |
| 18 | `Engen-main/Engen-main/engine/pending_copy_report.py` | — | No same-stem Rust source |
| 19 | `Engen-main/Engen-main/engine/pnl.py` | `rust-engine/src/pnl.rs` | Candidate only; behavior not compared |
| 20 | `Engen-main/Engen-main/engine/profile_store.py` | `rust-engine/src/profile_store.rs` | Candidate only; behavior not compared |
| 21 | `Engen-main/Engen-main/engine/rpc_policy.py` | `rust-engine/src/rpc_policy.rs` | Candidate only; behavior not compared |
| 22 | `Engen-main/Engen-main/engine/safety.py` | `rust-engine/src/safety.rs` | Candidate only; behavior not compared |
| 23 | `Engen-main/Engen-main/engine/signature_store.py` | `rust-engine/src/signature_store.rs` | Candidate only; behavior not compared |
| 24 | `Engen-main/Engen-main/engine/solana_public.py` | `rust-engine/src/solana_public.rs` | Candidate only; behavior not compared |
| 25 | `Engen-main/Engen-main/engine/solana_validation.py` | `rust-engine/src/solana_validation.rs` | Candidate only; behavior not compared |
| 26 | `Engen-main/Engen-main/engine/source_freshness.py` | `rust-engine/src/source_freshness.rs` | Candidate only; behavior not compared |
| 27 | `Engen-main/Engen-main/engine/telegram_bot.py` | — | No same-stem Rust source |
| 28 | `Engen-main/Engen-main/engine/transaction_analysis.py` | `rust-engine/src/transaction_analysis.rs` | Candidate only; behavior not compared |
| 29 | `Engen-main/Engen-main/engine/transaction_monitor.py` | `rust-engine/src/transaction_monitor.rs` | Candidate only; behavior not compared |
| 30 | `Engen-main/Engen-main/engine/transaction_processor.py` | `rust-engine/src/transaction_processor.rs` | Candidate only; behavior not compared |
| 31 | `Engen-main/Engen-main/engine/wallet_monitor.py` | `rust-engine/src/wallet_monitor.rs` | Candidate only; behavior not compared |
| 32 | `Engen-main/Engen-main/main.py` | `rust-engine/src/main.rs` | Entry-point relation only; runtime parity not established |
| 33 | `Engen-main/Engen-main/run_dashboard.py` | — | No same-stem Rust source |
| 34 | `Engen-main/Engen-main/tools/collect_wallet_transactions.py` | — | Operational tool; no same-stem Rust source |
| 35 | `Engen-main/Engen-main/tools/evaluate_transaction_labels.py` | — | Operational/evaluation tool; classification as production pending |
| 36 | `Engen-main/Engen-main/tools/verify_profile_store_recovery.py` | — | Recovery utility; classification as production pending |
| 37 | `main.py` | `rust-engine/src/main.rs` | Root entry-point relation only; runtime parity not established |
| 38 | `run_dashboard.py` | — | Root dashboard wrapper; no same-stem Rust source |

## Interpretation and limitations

- A same-stem filename is only a search hint. It does not prove equivalent behavior, complete API coverage, matching error semantics, persistence compatibility, or production readiness.
- A missing same-stem file does not prove the behavior is absent: it may be composed in another Rust module or intentionally remain a peripheral/UI concern. That requires source inspection.
- The three Rust integration-test files are not Python production equivalents.
- This path set is generated from the exact canonical tree SHA above. Any canonical commit changes the tree and requires regenerating this inventory.
- No Python or Rust source file was changed by this inventory task.

## Required next audit pass

For each path, inspect the complete Python file, its callers, and relevant tests; inspect the complete candidate Rust module and its tests; record exported behavior, side effects, persistence contract, error semantics, and explicit parity gaps. Classify every path as `PARITY_VERIFIED`, `PARTIAL`, `MISSING`, `PERIPHERAL_JUSTIFIED`, or `NOT_YET_REVIEWED` only when supported by source/test evidence. Do not infer parity from filenames.

## Safety

This audit used Git metadata and source paths only. It did not open any application database, access user data, run the application, collect secrets, add dependencies, or enable live trading/signing/broadcasting. No merge, deployment, production cutover, or paid service was used.
