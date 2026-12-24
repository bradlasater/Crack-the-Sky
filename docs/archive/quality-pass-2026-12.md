# Improvement plan — full-repo quality pass

> **Archived.** This file is history and is not updated. Open items are in
> [`docs/backlog.md`](../backlog.md); decisions are in [`docs/decisions/`](../decisions/README.md).

Branch: `chore/quality-pass` (from `main` at `cdb5986`). Written 2026-12-10.

This plan comes from nine read-only audits (correctness ×2, structure,
simplification, hardening, code comments, prose docs, tests ×2). They reported
117 findings. I checked the bug claims myself against the code, and in several
cases I ran the code. This plan keeps only the findings that are real.
Findings that are low value or not worth the risk are listed in
"Left alone" at the end, with the reason.

**Baseline** (Phase 0): ruff clean · compileall clean · pytest 1536 passed,
15 skipped (the 15 skips are by design). Phase 3 must end at the same or
better result.

**How to read this plan**

- Part A is the work I will do after your go-ahead. It has six work units.
  No two units change the same file, so they can run in parallel.
- Part B lists changes that would change behavior, landed data, CI or a
  public interface. **I will not do any of them without your approval.**
- Part C lists data on the box that may already be damaged by the bugs below.
  Code cannot fix this. It needs an operator check.
- Part D lists what I decided to leave alone, and why.

Every bug fix gets its own commit and a test that fails before the fix.

---

## Part A — work units (no approval needed)

### Unit 1 — shared job helpers and the "replace this partition" writer

**Owns these files:**
- `ingest/common/cli.py`
- `ingest/common/landing.py`
- `pricing/term_structure.py`
- `pricing/surface.py`
- `signals/spot.py`
- `signals/har_rv.py`
- `ingest/jobs/dividends_sync.py`
- `ingest/jobs/underlying_bars.py`
- `ingest/jobs/grouped_daily.py`
- `ingest/jobs/reconcile.py`
- their tests: `tests/test_landing.py`, `tests/test_healthchecks.py`,
  `tests/test_reconcile.py`, `tests/test_grouped_daily.py`,
  `tests/pricing/test_term_structure.py`, `tests/signals/*`
- new test files as needed

| # | Kind | Finding | Change |
|---|---|---|---|
| 1.1 | **bug** | `pricing.term_structure` and `pricing.surface` ignore `--date=YYYY-MM-DD` (the one-token form). The default T-1 date is added after it, and argparse keeps the last value, so a manual rebuild writes the wrong day. I confirmed this at `term_structure.py:343` and `surface.py:1010`. | Add one helper in `cli.py` that adds `--date <T-1>` only when no `--date` or `--date=` is present. It computes T-1 against `config.default_data_root()`. Use the helper in every `main()` this unit owns: term_structure, surface, spot, har_rv, grouped_daily, underlying_bars and reconcile. |
| 1.2 | **bug** | Five of those copies compute T-1 against `os.environ` only. A `DATA_ROOT` that is set only in `.env` is missed, and the wrong holiday calendar is used. This is the bug already fixed in reconcile and coverage_audit; IMPROVEMENTS.md records it as closed, but 7 copies still have it. | Fixed by the helper in 1.1. It affects hand runs only, because timers export `DATA_ROOT`. |
| 1.3 | **bug** | A second `dividends_sync` run on the same day adds a second file with the same rows. `signals.spot` then sees every dividend twice: the agent's repro showed `pv_dividends` going from 1.798 to 3.596. This happens on a retry, a systemd restart or a hand run. | Add `landing.replace_clean(dataset, dt, records, job, data_root)`: snapshot this job's files, write the new file, then quarantine only the snapshot. This is exactly the pattern in `term_structure.write_rows`. Use it in dividends_sync. |
| 1.4 | **bug** | `underlying_bars` and `grouped_daily` can process the same session twice: after a Monday holiday, Tuesday's T-1 is Friday again. The second run appends a second file of the same bars. | Use `replace_clean` for their clean writes. Raw JSONL stays append-only, because raw is the archive. |
| 1.5 | refactor | The same "snapshot, write, quarantine" writer is copied 4 times (term_structure, surface, har_rv, spot). | Replace the 4 copies with `replace_clean`. The same calls happen in the same order. |
| 1.6 | hardening | A clean parquet file is written directly to its final name. A crash mid-write leaves a broken file, and that file makes every read of the partition raise (agent repro: `ArrowInvalid`). | In `landing.py`, write to a hidden temporary name in the same folder that does not match `*.parquet`, then `os.replace` it to the final name. |
| 1.7 | hardening | When a Healthchecks ping fails, the error message is printed to stderr. That message includes the full URL, and the URL includes the ping key. In `box.yml`, stderr goes into the public Actions logs. | In `cli.ping`, print the exception type and the host only, never the URL path. |
| 1.8 | docs | The `run_job` docstring says a failed T-1 job "waits a full day" because "cron has no backoff". The systemd units now restart failed jobs. The `main()` docstrings in term_structure and surface also describe the T-1 convention wrongly. `har_rv._fit` uses "ddof" wrongly. | Rewrite these in simple B2 English. |
| 1.9 | types | `run_job` is annotated `-> None`, but 7 `main() -> int` functions `return run_job(...)`. Some other annotations are also too wide or wrong (DOCC-14). | Fix the annotations so they match what is really passed and returned. |
| 1.10 | tests | The entry points of the four scheduled reductions (term_structure, surface, spy_spot and rv_forecast) have no in-process test (TEST-Q-5). The skip and dry-run branches of `reconcile._main` are also untested (TEST-I-8). | Before refactoring, add characterization tests that pin how these behave today: an empty session fails loudly, dry-run writes nothing, and a normal run writes one file. Then refactor. |

### Unit 2 — flat files and the audits

**Owns these files:**
- `ingest/jobs/flatfile_pull.py`
- `ingest/jobs/coverage_audit.py`
- `ingest/jobs/history_audit.py`
- `tests/test_flatfile_retry.py`
- `tests/test_flatfile_refilter.py`
- `tests/test_coverage_audit.py`
- `tests/test_history_audit.py`
- new test files as needed

| # | Kind | Finding | Change |
|---|---|---|---|
| 2.1 | **bug** | Running `refilter.sh` (`flatfile_pull --replace`) on a date that `reconcile` already rewrote stores every `option_minute_bars` row twice. `--replace` looks only for `flatfile_pull-*` files, but reconcile's output is named `reconcile-*`, so it is never moved aside. Two agents reproduced this independently (2→4 rows, 5→10 rows). `coverage_audit` does not check this partition, and its comment says this cannot happen. | When `--replace` rewrites `option_minute_bars`, also quarantine that date's `reconcile-*` files. Their rows are a copy of the flat-file rows that are being replaced. Correct the coverage_audit comment. |
| 2.2 | **bug** | One bad object in the flat-file heal sweep raises out of `_backfill`, so the run stops before the T-1 pull. Every later run then fails the same way (agent repro: `BadGzipFile`). | Catch the error for each (day, dataset), log it, and count it as `backfill_failed`. Then continue to the T-1 pull. The run still ends non-zero if anything failed, so the failure is still loud. |
| 2.3 | **bug** | `flatfile_pull` and `history_audit` compute their default T-1 against `os.environ` only (same as 1.2). | Pass `config.default_data_root()`, as reconcile and coverage_audit already do. I'm keeping the inline form here so this unit does not depend on Unit 1's helper. |
| 2.4 | **bug** (low) | `history_audit` treats a 404 for a day with no data as a permanent holiday in `trading_days.json`. A day whose flat file is not published *yet* is then never asked about again. Today only a hand run with a recent `--end` can hit this. | Do not save a `False` answer for days less than 7 calendar days old. Report them as UNKNOWN for now. |
| 2.5 | refactor | Six `except ImportError` guards around `pyarrow` can never fire, because pyarrow is a hard dependency. | Remove them. |
| 2.6 | docs | `flatfile_pull` docstrings still say SPY/SPX only. VIX and VIXW were added later. One docstring points to "SPEC", a file that has never been in the repo. | Fix the wording (B2 English). |
| 2.7 | tests | The alert decision in `coverage_audit._main_fn` and `check_partitions` has no test. The agent checked this by breaking both on purpose (alert swallowed, `check_partitions` always PASS), and the whole suite still passed (TEST-I-4). The success path of `--replace` (TEST-I-6) and the S3 auth exit codes (TEST-I-7) are also untested. | Add tests for each. Add the characterization tests first, then make the fixes above. |

### Unit 3 — pricing, canary and marketdata (comments, one bug fix, tests)

**Owns these files:**
- `pricing/drift_check.py`
- `pricing/from_market.py`
- `ingest/common/rates.py`
- `marketdata/opra.py`
- `marketdata/validate.py`
- `tests/pricing/test_drift_check.py`
- `tests/pricing/test_drift_identities.py`
- `tests/pricing/test_from_market_chain.py`
- `tests/pricing/test_iv.py`
- `tests/pricing/test_iv_american.py`
- `tests/pricing/test_surface.py` (test-only edit, see 3.6)
- `tests/marketdata/*`
- new test files as needed

`tests/pricing/test_surface.py` is assigned here only for the TEST-Q-10 fix. Unit 1 must not touch it, so I'll move Unit 1's surface tests into a new file.

| # | Kind | Finding | Change |
|---|---|---|---|
| 3.1 | **bug** | `greeks_asof(data_root=...)` ignores `data_root` for the rate curve. `resolve_r` calls `rate_for(asof, T)` without passing it, so the curve always comes from the `DATA_ROOT` environment variable. Production is not affected, but staging runs and tests read the wrong curve. | Pass `data_root` through `resolve_r` to `rate_for`. |
| 3.2 | docs | The `drift_check` docstrings say `DEFAULT_R` (0.04) is "the fallback when no curve has been landed". No code reads it. With no curve, every row is "uninvertible" and the canary fails. | Say what really happens. I'll keep the constant, because two tests assert its value; Part B asks whether to remove it. |
| 3.3 | docs | The `drift_check` docstring presents the gamma-pair and vega-pair checks as real checks. Both legs use the same S, K, T, r, q and the same shared sigma, so they cannot fail. | Document that only put-call parity and reprice are real checks. Changing the checks themselves is Part B item B3. |
| 3.4 | perf | Rebuilding the archive reads the whole `treasury_yields` history again for every date. That is about 0.12 s per date, or about 2 minutes per 1,000 sessions. | Cache the parsed history once per data root. Keep the tie rule and the "no row at or before" error exactly as they are. |
| 3.5 | docs | Smaller wrong comments: the stale-trade threshold comment blames the sweep time, but the cause is the 16:15 options close (DOCC-11). The "Longest-first" comment sits on a tuple that is not longest-first (DOCC-10). One check in `validate.main` cannot fire (DOCC-17). There is stale wording in drift_check (DOCC-16). | Fix the wording. |
| 3.6 | tests | Several rules are untested or weakly tested: <ul><li>the canary's "more than fail_frac of names fail" rule is never tested with a mix of passing and failing names (TEST-Q-3)</li><li>schema type-mismatch rejection (TEST-Q-4)</li><li>the IV "bracket has no sign change" branches (TEST-Q-6)</li><li>the `index_forwards` guards (TEST-Q-9)</li><li>the malformed-ticker FAIL (TEST-Q-11)</li><li>the American intrinsic → IV 0 path (TEST-Q-14)</li><li>two `pytest.raises` that catch any `ValueError` or `Exception` (TEST-Q-12, TEST-Q-13)</li><li>a `fit_slice` test that passes through the iteration cap, not the guard its docstring names (TEST-Q-10)</li></ul> | Add the missing tests. Make the two broad `raises` checks match the exact error. That makes them stricter, never weaker. |
| 3.7 | tests | `contract_row` in `tests/marketdata/conftest.py` is never used. | Remove it. |

### Unit 4 — ingest capture modules: comments, one bug fix, test isolation

**Owns these files:**
- `ingest/__init__.py`
- `ingest/common/http_client.py`
- `ingest/common/market_gate.py`
- `ingest/common/ratelimit.py`
- `ingest/schemas/__init__.py`
- `ingest/jobs/__init__.py`
- `ingest/jobs/snapshot_sweep.py`
- `ingest/jobs/ws_minute_bars.py`
- `ingest/jobs/trades_watchlist.py`
- `tests/conftest.py`
- `tests/test_market_gate.py`
- `tests/test_trades_watchlist.py`
- `tests/test_eod_dayaggs_rest.py`
- `tests/test_ratelimit.py`
- `tests/test_ws_minute_bars.py`

| # | Kind | Finding | Change |
|---|---|---|---|
| 4.1 | **bug** (low) | `trades_watchlist` is meant to fail the run when every polled ticker errors, but it compares the error count with *all* tickers, not with the tickers that were due. So when only some are due and all of them fail, the run reports success. | Compare with the due tickers. |
| 4.2 | hardening | `save_calendar` writes `trading_days.json` in place. A crash mid-write leaves broken JSON, and the pricing calendar reads that file. | Write to a temporary file, then `os.replace`. The bytes on disk stay the same. |
| 4.3 | docs | <ul><li>Four modules point to "SPEC" / "SPEC.md", which has never been in the repo. The repo is public, so a reviewer finds a dead reference (DOCC-3).</li><li>Three comments in `ingest/schemas` contradict the code (DOCC-4).</li><li>The `latest_contracts` docstring gives a reason that is no longer true (DOCC-6).</li><li>Root lists still say SPY/SPX only (DOCC-7).</li><li>There is stale wording about the scheduler and the rate limiter (DOCC-16).</li><li>A ClickHouse leftover remains in `ingest/__init__.py` (DOCC-13).</li></ul> | Fix the text in B2 English. Replace each SPEC reference with what it meant, or with a pointer to the right `docs/` page. |
| 4.4 | tests / hygiene | The test setup has several problems: <ul><li>conftest does not pin `DATA_ROOT`, `LOG_ROOT` or `TZ_NAME`;</li><li>`Settings.load()` leaks `LOG_ROOT` from one test into later tests;</li><li>a few tests can read the real `.env` and `/data/massive` (TEST-I-11);</li><li>the secret-scrub list misses `MASSIVE_S3_ACCESS_KEY_ID`, `MASSIVE_S3_SECRET_ACCESS_KEY` and `DRIFT_ALERT_WEBHOOK`. This matters because box.yml runs pytest next to the live credentials (HARD-4).</li></ul> | Pin the three variables to temporary values in an autouse fixture, and extend the scrub list. Run the full suite; any test that breaks was reading real machine state, and I will report it rather than hide it. |
| 4.5 | tests | The eod_dayaggs resume test does not check row counts (TEST-I-12). The `_saturate` helper in `test_ratelimit.py` is never used. | Add the row-count assertion. Remove the unused helper. |

### Unit 5 — operator scripts and repo config

**Owns these files:**
- `scripts/purge_foreign_roots.py`
- `scripts/backfill.sh`
- `scripts/refilter.sh`
- `scripts/bootstrap.sh`
- `scripts/prune_raw.sh`
- `scripts/cronjob.sh` (comment only)
- `scripts/setup_healthchecks.py` (comment only)
- `scripts/build_surface.py` (docstring only)
- `scripts/build_term_structure.py` (docstring only)
- `.gitignore`
- `tests/test_prune_raw.py`
- `tests/test_backfill.py`
- new `tests/test_purge_foreign_roots.py`
- new `tests/test_build_spy_spot.py`

| # | Kind | Finding | Change |
|---|---|---|---|
| 5.1 | **bug** | `purge_foreign_roots.py` moves every zero-row file out of `clean/`. For an empty table, `pc.all(mask)` returns null, and the script reads that as "has foreign rows". I confirmed this. The file is quarantined, not deleted, but the partition then looks missing. The script has no tests at all. | Skip zero-row files. Add a test file that covers the clean, mixed, all-foreign and empty cases, the forwards verify step, and the dry-run default. |
| 5.2 | **bug** | `backfill.sh` prints "done" and exits 0 even when some dates failed. | Collect the failed dates in both the serial and the parallel modes, list them at the end, and exit non-zero. A failed date still does not stop the batch. |
| 5.3 | **bug** | `refilter.sh` reads `DATA_ROOT` from `.env` even when it is already set in the environment. It also does not pass it to the Python it starts. So a staging refilter checks disk space and raw files on the wrong root. `backfill.sh` and the Python jobs let the environment win. | Resolve `DATA_ROOT` the same way `backfill.sh` does, and export it. |
| 5.4 | hardening | `bootstrap.sh` creates `.env` with the default umask. `.gitignore` ignores `.env` but not copies such as `.env.bak` or `.env.box`, and the repo is public. | `chmod 600` after the copy. Add `.env.*` and `!.env.example` to `.gitignore`. |
| 5.5 | docs | Comments are out of date: <ul><li>`cronjob.sh` says scheduled runs "always get 8" BLAS threads. They don't: an 8 in `.env` beats the fallback, and IMPROVEMENTS.md already records this (DOCC-12).</li><li>`setup_healthchecks.py` defends its own `.env` parser with a claim that is no longer true (STRUCT-12).</li><li>The `build_surface.py` and `build_term_structure.py` docstrings say the curve is loaded once per range. It is loaded once per date (DOCC-9).</li><li>`prune_raw.sh` has a ClickHouse leftover.</li></ul> | Fix the text. |
| 5.6 | tests | The main deletion loop of `prune_raw.sh` (raw datasets gated by the manifest, the retention cutoff, and the folders it must never touch) has no test (TEST-I-5). `scripts/build_spy_spot.py` has no test (TEST-Q-7). | Add tests. `prune_raw.sh` deletes data, so its test also checks that nothing outside the allowed raw datasets is touched. |
| 5.7 | refactor | `purge_foreign_roots.py:63` has an unused constant. | Remove it. |

### Unit 6 — prose documentation

**Owns these files:**
- `README.md`
- `docs/*.html`
- `docs/plans/*.md` (status headers only)
- `IMPROVEMENTS.md`
- `PLAN.md`
- `.env.example` (comments only)
- `.github/workflows/box.yml` (comments only)
- `tests/test_docs_drift.py` (see 6.2)

| # | Kind | Finding | Change |
|---|---|---|---|
| 6.1 | docs | `docs/box-operations.html` has three problems: <ul><li>it still says the credentialed runner is fine "for a private, single-owner repo". The repo is public on purpose, and `box.yml` already says that premise was never true;</li><li>it tells the operator to pass the Healthchecks management key with `--api-key`, which the script itself warns leaks the key into the journal;</li><li>its unit and check counts are wrong: it says 22 units, 20 jobs, 22 checks, and `schedule.json` has 23, 21 and 23.</li></ul> | Fix all three. |
| 6.2 | docs | `docs/latent.html` lists seven holes as live that the code shows are fixed, and it leaves out holes that are still open. | Update the list. **One drift test in `tests/test_docs_drift.py` pins the old text.** I'll change that test only so that it pins the new, true text. The test will not check less than it does now. |
| 6.3 | docs | <ul><li>`ingest.html` marks `underlying_day_bars` "write-only", but `signals.spot` reads it every day.</li><li>`not-built.html` says the off-ATM surface check is not built, but it is.</li><li>The README leaves out the VIX chain and the `signals/` package.</li><li>`PLAN.md` links to `preview.html`, which is not in the repo.</li><li>The early-close section of `red-day.html` describes the old behavior, and its "which red" table misses `flatfile_pull`, which is red by design after 12:00.</li><li>`knobs.html` and `canary.html` repeat the `DEFAULT_R` fallback claim.</li><li>There are stale status headers in `docs/plans/`.</li></ul> | Fix each one. Dated history entries stay as they are, because they are a log. |
| 6.4 | docs | `.env.example`: the drift-check comment says "No rates warehouse". The knob text disagrees with the rate limiter (DOCP-12). | Fix the comments only. Whether to comment out `DRIFT_CHECK_R=0.04` is Part B item B8. |
| 6.5 | docs | `box.yml` header: 22:17 UTC is not "mid-afternoon ET", and box.yml no longer "turns coverage_audit into an alarm". | Fix the comment. No YAML keys change. |
| 6.6 | docs | Some pages are harder than B2 English: `ingest.html` (four rows), `data-flow.html` ("Derived"), and `pricing.html` (SVI surface). | Rewrite those passages in simple English, keeping the technical meaning exact. |
| 6.7 | docs | Records about the fixes in Units 1–5 (for example, IMPROVEMENTS.md's entry on the `.env` DATA_ROOT default). | Update the records, in the same commit style. |

---

## Part B — needs your decision (I will not do these without approval)

Ranked by value.

| # | What | Why it needs you | My recommendation |
|---|---|---|---|
| **B1** | **American (CRR) bump greeks are wrong.** The spot and strike bumps are 1e-4·S, about 70× smaller than the tree's node spacing, and the tree price is piecewise linear between nodes. I ran it: at the money, 30 days, σ=0.2, **call gamma = −5e-12** against 0.0116 from Black-Scholes, and **put gamma = 0.0015**. dual_gamma, speed, zomma, color and vanna are noise too. `engine.py:268-333`. | It changes every SPY `own_gamma` and the higher-order greeks. The characterization test (`test_bump_greeks_characterization.py`) pins the wrong values as expected, so I would have to update those expected values. That is a test change, so you should see it first. | **Fix.** Use bumps sized to the node spacing (or read gamma from the tree nodes), add a test against Black-Scholes for a call with no dividends (where American = European), and regenerate the expected values. |
| **B2** | **AM-settled expiries count the expiry-day session.** For SPX monthlies, VIX and VIXW, the session count `(start, end]` includes expiry day, but these options settle at the open, so that day adds no variance. The agent measured IV about 10% low at 4 sessions and 1.7% low at 22 sessions. `term_structure.py:174`, `surface.py:817`, `calendar.py:131`. No plan document records this. | It changes values already landed in `atm_term_structure` and `vol_surface`, and it needs an archive rebuild. It also crosses into the staging-rebuild plan in `docs/plans/trading-day-calendar.md`. | **Fix, in its own PR**, together with the staged rebuild that plan already describes. Not in this pass. |
| **B3** | **The canary's gamma and vega pair checks cannot fail.** | Changing them to compare the stored `own_gamma` and `own_vega` of call against put would make the canary stricter, and it could go red on real data. | Replace them with checks on the stored greeks, but first run in report-only mode for a week. |
| **B4** | **`ws_minute_bars_alive` pages on every weekday holiday and every half day.** The job does not go through `run_job`, so its holiday exit never pings this check. On a half day the capture ends at 13:35, but the check expects pings until 15:55. | The agents' fix (one ping at 09:25) would **not** work. The check expects a ping every 5 minutes, so one ping keeps it green only until about 10:10. Real options: (a) on a closed day the job stays up and pings every 5 min until 15:55; (b) `setup_healthchecks.py` sets the check's schedule to exclude holidays; Healthchecks cannot do this, so it is not really an option; (c) accept the page and document it. | **(a)**. It is small and keeps the alert honest. |
| **B5** | **A failed websocket capture is turned green 10 s later.** At the end of the window, a 0-row or writer-error capture exits 1 and pings `/fail`. systemd restarts it 10 s later, `_window` sees the window is closed, and the job pings success. The page fires, then clears itself. | Changes monitoring behavior. | On the "window already closed" path, ping success only if today's run log has a successful end. Otherwise exit 0 without a ping. |
| **B6** | **Runner hardening.** See `docs/box-operations.html`. | It needs GitHub settings that only you can change. | Apply the settings and the runner hook described there. |
| **B7** | **CI hardening.** `actions/*` are used by tag, not by commit SHA. There is no `permissions:` block, and checkout keeps its token. `ansible-core` is installed unpinned on the credentialed runner. | It changes CI on the credentialed runner. SHA pins need someone to look up the current SHAs. | Add `permissions: contents: read` and `persist-credentials: false` now. Pin the SHAs and the `ansible-core` version, with Dependabot to keep them current. |
| **B8** | **`.env.example` has a live `DRIFT_CHECK_R=0.04`.** `bootstrap.sh` copies it to `.env`, so a new box would price the canary at a flat 4% instead of using the Treasury curve. Your live `.env` does **not** set it; I checked only that the key is absent, without reading any values. | It changes the default config of a new box. | Comment the line out. |
| **B9** | **`holidays_sync` overwrites `holidays.json` with whatever the API returns, including an empty list.** | The job would start to fail on an empty response. | Fail the job on an empty list and keep the old file. |
| B10 | **Operator scripts ping the production Healthchecks checks** (`backfill.sh`, `refilter.sh`, `repair.sh`). This is already in IMPROVEMENTS.md, but the record misses `repair.sh`. | It changes monitoring. | Set `HEALTHCHECKS_PING_KEY=` (empty) for the jobs these scripts start. |
| B11 | **Credentials are added to URLs the vendor supplies** (`next_url`, the Flex `<Url>`) with no check of the host or scheme. | A real vendor host change would then stop pagination loudly. | Allow only `https` on the known hosts. |
| B12 | **Job lock files live in `/tmp`** under predictable names. | It changes the lock path; deploy between sessions. | Move them to `$XDG_RUNTIME_DIR`. Low priority. |
| B13 | Small behavior changes: <ul><li>the `from_market` CLI with no `--asof-ns` measures stale-trade age and T from the trade time (CORR-Q-4);</li><li>`spot.calibrate` counts moves across missing sessions as daily moves (CORR-Q-6);</li><li>`read_partition` lists the whole dataset for each read, which is quadratic, and fixing it changes when a malformed sibling folder raises (SIMP-4);</li><li>removing the unused `DEFAULT_R` means changing two tests that assert its value.</li></ul> | Each one changes output or a test. | Fix CORR-Q-6 and SIMP-4. Leave the other two. |

## Part C — data on the box that may already be damaged (operator check)

Fixing the code does not repair data that was already written. Please check:

1. **Doubled `option_minute_bars`.** Any date that `refilter.sh` processed after `reconcile` had rewritten it has two files per partition (`reconcile-*` and `flatfile_pull-*`). I can write a read-only script that lists them. The fix is to quarantine the `reconcile-*` file on each listed date.
2. **Doubled dividends.** Any `dividends` partition with two or more `dividends_sync-SPY-*` files. A read-only check would count files for each `dt=`.
3. **Empty files that `purge_foreign_roots --apply` moved out.** If you have run `--apply`, the JSONL receipt lists every file with `emptied`. Those files can be hard-linked back from `_quarantine/foreign-roots/`.
4. **Duplicate underlying bars after a holiday** (from 1.4). The same kind of check as item 2.

I can write these checks as one read-only script, if you want.

## Part D — left alone on purpose

- **The 93 files that are not `ruff format`-clean.** Reformatting would bury the real changes.
- **Splitting the large modules** (`coverage_audit`, `drift_check`, `from_market`, `surface`). High risk for little gain; no audit found a strong reason.
- These would make diffs bigger for little gain:
  - **STRUCT-6:** build-script helper duplication.
  - **STRUCT-7:** the other five atomic `_meta` JSON writes. They are already atomic; only `save_calendar` was not, and 4.2 fixes it.
  - **STRUCT-8, STRUCT-10, SIMP-13:** OPRA root split, DATA_ROOT helpers, three-line helper copies.
- **STRUCT-9 (manifest parsed in four places).** Merging them would change what happens on a broken manifest (crash vs. silent rebuild). That needs a decision first.
- **The `--date` helper in `flatfile_pull`, `history_audit` and `coverage_audit`.** These three keep their correct inline form, so that Unit 2 does not depend on Unit 1. I can switch them to the shared helper later in one small follow-up commit.
- **Performance work that is not worth it at today's sizes:**
  - **SIMP-5:** rv_forecast takes 1 s per day.
  - **SIMP-8:** a second gzip check.
  - **SIMP-10:** a per-ticker Python loop in the audit.
- **SIMP-6 and SIMP-7.** Removing the dead `data_root` parameter (SIMP-6) would mean editing scripts in another unit. The row-at-a-time parser (SIMP-7) is still used as a test oracle.
- **CORR-Q-5 (day-bar discounting uses vol time).** The numbers move by about 1e-5. I'll fix the docstring as part of Unit 6, not the code.
- **CORR-I-12 (stuck pagination cursor) and CORR-I-13 (backfill_underlying exit 2).** The first is already in IMPROVEMENTS.md; the second is a rare operator path.

## Phase 3 mechanics (after your go-ahead)

- I'll use `/batch`, with one worktree per unit, created from `chore/quality-pass`.
- Each worktree gets its own venv. The root venv's editable install points at the root checkout, so it would test the wrong tree.
- Each unit gets its section of this plan, the repo conventions (B2 English, comments explain why, no reformatting, never weaken a test) and the check commands.
- Each unit commits separately by kind: bug fix, refactor, hardening, docs, tests.
- I'll merge the units one at a time and run the full suite after each merge. Then a fresh reviewer agent reads only the branch diff.
- Nothing is pushed.

---

## Phase 3 assignment (approved 2026-12-10: Part A plus all of Part B)

All of Part B is approved. Part B items are added to the units below. The
file lists here replace the lists above. No two units touch the same file.

- **Unit 1 — shared helpers and ingest jobs.** Owns `ingest/common/cli.py`,
  `ingest/common/landing.py`, `ingest/jobs/dividends_sync.py`,
  `ingest/jobs/underlying_bars.py`, `ingest/jobs/grouped_daily.py`,
  `ingest/jobs/reconcile.py`, `ingest/jobs/holidays_sync.py`,
  `tests/test_landing.py`, `tests/test_healthchecks.py`, `tests/test_reconcile.py`,
  `tests/test_grouped_daily.py` and new test files. Items: 1.1 (the helper, used in
  the jobs this unit owns), 1.2, 1.3, 1.4, 1.6, 1.7, 1.8 (`run_job` docstring),
  1.9 (in its own files), 1.10 (reconcile part), **B9**. Adds
  `landing.replace_clean`, but uses it only in its own files.
- **Unit 7 (new) — derived data: pricing reductions and signals.** Owns
  `pricing/term_structure.py`, `pricing/surface.py`, `pricing/calendar.py`,
  `pricing/daycount.py`, `signals/spot.py`, `signals/har_rv.py`,
  `tests/pricing/test_term_structure.py`, `tests/pricing/test_calendar.py`,
  `tests/pricing/test_daycount.py`, `tests/pricing/test_year_fraction.py`,
  `tests/signals/*` and new test files. Items: 1.1/1.2 fixed inline (`--date=` and
  `default_data_root`), 1.8 (its docstrings), 1.9 (its files), 1.10 (the four
  reductions' `_main_fn`), CORR-Q-5 docstring, **B2**, **B13 spot.calibrate**.
- **Unit 2 — flat files and audits.** Unchanged.
- **Unit 3 — pricing, canary, marketdata.** Also owns `pricing/engine.py`,
  `tests/pricing/test_bump_greeks_characterization.py`, `tests/pricing/test_american.py`.
  Adds **B1**, **B3**, **B13 from_market CLI as-of**.
- **Unit 4 — ingest capture.** Also owns `ingest/jobs/ibkr_executions.py`,
  `tests/test_ibkr_executions.py`, `tests/fixtures/flex_trades.xml`,
  `tests/test_http_client.py`. Adds **B4** (option a), **B5**, **B11**,
  **B13 read_partition listing**, and replaces the real-looking IBKR account id
  in the fixtures with a fake one (repo is public).
- **Unit 5 — scripts, deploy and CI.** Also owns `scripts/repair.sh`,
  `tests/test_cronjob.py`, `.github/workflows/ci.yml`, `.github/workflows/box.yml`
  (including the DOCP-11 comment, moved from Unit 6), new `.github/dependabot.yml`,
  new `deploy/runner/`. Adds **B6** (runner job-started hook script; the GitHub
  setting is yours), **B7**, **B10**, **B12**.
- **Unit 6 — prose docs.** No longer touches `box.yml`. Adds **B8**.

**Integration commits I make after all merges** (they need more than one unit's
files): switch the remaining `--date` copies (Unit 2, Unit 7) to Unit 1's helper;
replace the four partition writers in Unit 7's files with `landing.replace_clean`;
remove `DEFAULT_R` (**B13**) with its two test assertions; update the docs for
the Part B behavior changes.

**Not done by code:** B6 step 1 (the GitHub fork-approval setting), the archive
rebuild that B2 needs, and the Part C data checks. The old account id also
stays in git history.
