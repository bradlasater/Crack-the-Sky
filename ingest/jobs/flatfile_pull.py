"""Pull Massive flat files (S3) for the previous trading day and keep our option roots.

For each dataset (``trades_v1``, ``minute_aggs_v1``, ``day_aggs_v1``) the job
HEADs ``us_options_opra/{ds}/{YYYY}/{MM}/{YYYY-MM-DD}.csv.gz`` on bucket
``flatfiles`` (endpoint ``https://files.massive.com``, signature v4). While
the file is not yet published (404) and it is before 12:00 ET, the job sleeps
300s and retries. The object is downloaded to
``raw/flatfiles/{ds}/dt={date}/``, gzip-validated, then filtered to tickers
whose whole OPRA *root* is one of ``OPTION_ROOTS`` (SPY, SPX, SPXW, VIX, VIXW;
a prefix match would also keep ETFs such as SPXL and VIXY). The kept rows are
written as clean parquet (``option_trades`` / ``option_minute_bars`` /
``option_day_bars`` with ``src='flatfile'``), and a manifest entry is appended
to ``_meta/flatfile_manifest.json``.

S3 auth failures (InvalidSignature / AccessDenied / 403) print a clear
"fix S3 creds in .env" message and exit 3.

A local copy whose md5 matches the manifest is reused instead of downloaded;
``--force-download`` overrides.

Default ``--date`` is the previous trading day; pass ``--date`` to backfill.

A dataset the vendor has not published by ``RETRY_UNTIL_ET`` raises
``FlatfilePullError``: exit 1, a ``/fail`` ping, and systemd tries again. The
other ways a dataset can be missing (out of entitlement, absent for a
historical date, ``--dry-run``) exit 0.

Without an explicit ``--date`` the job first sweeps the last
``BACKFILL_LOOKBACK`` session days and re-pulls what the manifest shows is
missing; ``--no-backfill`` skips it. An error in that sweep fails the run only
after the T-1 pull. See docs/decisions/flatfile-late-publish.md.
"""

from __future__ import annotations

import csv
import fcntl
import gzip
import hashlib
import json
import sys
import time
from dataclasses import dataclass
from datetime import date
from datetime import time as dtime
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError

from ingest import schemas
from ingest.common import landing, market_gate
from ingest.common.cli import _is_retryable, run_job
from ingest.common.config import Settings, default_data_root
from ingest.common.logging_utils import JsonlLogger
from ingest.common.s3 import s3_client
from ingest.jobs import OPTION_ROOTS, keep_ticker, strip_flag  # noqa: F401  (shared root filter)

JOB = "flatfile_pull"
DATASETS = ("trades_v1", "minute_aggs_v1", "day_aggs_v1")
CLEAN_DATASET = {
    "trades_v1": "option_trades",
    "minute_aggs_v1": "option_minute_bars",
    "day_aggs_v1": "option_day_bars",
}

# The partition reconcile rewrites, and the job name on its files. Written
# out here, not imported: reconcile imports this module, so the import would
# be circular.
RECONCILED_DATASET = "option_minute_bars"
RECONCILE_JOB = "reconcile"

RETRY_SLEEP_S = 300
RETRY_UNTIL_ET = dtime(12, 0)  # T-1 file is normally published ~11:00 ET
CHUNK = 1024 * 1024

# How far back the self-heal sweep looks, in session days the manifest knows
# about. Ten covers a two-week vendor hiccup.
BACKFILL_LOOKBACK = 10

# How many backfill errors the FlatfilePullError message names.
MAX_ERRORS_SHOWN = 5

# Why a dataset produced no manifest entry. Only LATE is worth failing the run
# over: the vendor has not published yet but will, so a retry can still win.
# ABSENT and NOT_ENTITLED are permanent for that date and retrying either just
# alerts forever; DRY_RUN pulled nothing on purpose.
LATE, ABSENT, NOT_ENTITLED, DRY_RUN = "late", "absent", "not_entitled", "dry_run"


@dataclass
class PullResult:
    """One dataset's outcome for one date: the manifest entry, or why not."""

    entry: dict[str, Any] | None = None
    miss: str | None = None


class FlatfilePullError(RuntimeError):
    """A dataset the vendor should have published is still missing, or a
    backfill pull raised.

    Raised so run_job exits 1, pings /fail and lets systemd restart the unit.
    Deliberately absent from cli._is_retryable: a 30s wait is nothing against a
    vendor hours late. See docs/decisions/retry-layers.md.
    """

_AUTH_ERROR_CODES = {
    "InvalidSignature",
    "SignatureDoesNotMatch",
    "InvalidAccessKeyId",
    "AccessDenied",
    "Forbidden",
    "403",
}


# Re-exported so existing imports (and tests) keep working; the single source
# of truth now lives in market_gate.
previous_trading_day = market_gate.previous_trading_day


def s3_key(dataset: str, d: date) -> str:
    """Flat-file object key for ``dataset`` on ``d``."""
    return f"us_options_opra/{dataset}/{d:%Y}/{d:%m}/{d.isoformat()}.csv.gz"


def _s3_client(settings: Settings) -> Any:
    """Shared S3 client, after the creds precheck that exits 3 when unset."""
    if not settings.massive_s3_access_key_id or not settings.massive_s3_secret_access_key:
        _creds_fail("MASSIVE_S3_ACCESS_KEY_ID / MASSIVE_S3_SECRET_ACCESS_KEY are unset")
    return s3_client(settings)


def _creds_fail(detail: str) -> None:
    """Print how to fix the S3 keys, then exit 3.

    Exit 3, not 1, so that "a human must fix the keys in .env" stands apart
    from an ordinary failure. run_job never retries a SystemExit.
    """
    print(
        "ERROR: Massive flat-file S3 authentication failed "
        f"({detail}).\nFix the S3 creds in .env "
        "(MASSIVE_S3_ACCESS_KEY_ID / MASSIVE_S3_SECRET_ACCESS_KEY from the "
        "Massive dashboard -> S3 Access Keys), then re-run.",
        file=sys.stderr,
    )
    sys.exit(3)


def _is_auth_error(exc: ClientError) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in _AUTH_ERROR_CODES or status == 403


def _credentials_work(s3: Any, bucket: str) -> bool:
    """True when the current credentials can still talk to the bucket.

    A 403 on ``head_object`` is ambiguous: bad credentials, a dataset above
    the plan tier (``quotes_v1``), or a date outside the entitled history. A
    successful list proves the keys are fine and the 403 was about the object.
    """
    try:
        s3.list_objects_v2(Bucket=bucket, MaxKeys=1)
        return True
    except Exception:  # noqa: BLE001 - any failure here means assume auth broke
        return False


def _head_with_retry(
    s3: Any,
    bucket: str,
    key: str,
    logger: JsonlLogger,
    wait_for_publish: bool = True,
) -> str | None:
    """HEAD the object; ``None`` when it exists, else why it does not.

    Only ``LATE`` is worth failing the run over. Auth errors exit 3.

    When ``wait_for_publish`` (the T-1 case) a 404 is retried every 300s until
    12:00 ET. Pass ``wait_for_publish=False`` for older dates: there a 404
    means the file does not exist, so it is an immediate, logged miss.
    """
    while True:
        try:
            s3.head_object(Bucket=bucket, Key=key)
            return None
        except ClientError as exc:
            if _is_auth_error(exc):
                if not _credentials_work(s3, bucket):
                    _creds_fail(f"{exc.response.get('Error', {}).get('Code')}: {exc}")
                # Keys are fine: this object is out of entitlement (dataset
                # above the tier, or a date before the history window).
                logger.log("flatfile_not_entitled", key=key)
                return NOT_ENTITLED
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code not in ("404", "NoSuchKey", "NotFound"):
                raise
            if not wait_for_publish:
                logger.log("flatfile_absent", key=key)
                return ABSENT
            now = market_gate.now_et()
            if now.time() >= RETRY_UNTIL_ET:
                logger.log("flatfile_not_ready_giving_up", key=key, now=now.isoformat())
                return LATE
            logger.log("flatfile_not_ready", key=key, retry_in_s=RETRY_SLEEP_S)
            time.sleep(RETRY_SLEEP_S)
        except (EndpointConnectionError, NoCredentialsError) as exc:
            if isinstance(exc, NoCredentialsError):
                _creds_fail(str(exc))
            raise


SESSION_ORACLE = "trades_v1"


def manifest_dates(data_root: Path, dataset: str = SESSION_ORACLE) -> set[str]:
    """Dates this job has *finished* landing for ``dataset``, as ISO strings.

    The manifest entry is written after the parquet, so this is a completion
    record. It also proves that a past date was a session, which
    ``market_gate`` cannot: see docs/decisions/session-oracle.md.
    """
    path = landing.meta_path("flatfile_manifest.json", data_root)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable manifest knows nothing
        return set()
    if not isinstance(manifest, list):
        return set()
    return {
        e["date"] for e in manifest
        if isinstance(e, dict) and e.get("dataset") == dataset and e.get("date")
    }


def _manifest_entry(data_root: Path, dataset: str, d: date) -> dict[str, Any] | None:
    """The manifest row for this dataset+date, if we have landed it before.

    The row is written after the parquet, so it is a completion record.
    """
    path = landing.meta_path("flatfile_manifest.json", data_root)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, list):
        return None
    for entry in manifest:
        if (isinstance(entry, dict) and entry.get("dataset") == dataset
                and entry.get("date") == d.isoformat()):
            return entry
    return None


def _manifest_md5(data_root: Path, dataset: str, d: date) -> str | None:
    """The md5 recorded for this dataset+date, if we have pulled it before."""
    entry = _manifest_entry(data_root, dataset, d)
    return entry.get("md5") if entry is not None else None


def _file_md5(path: Path) -> tuple[int, str]:
    """``(bytes, md5_hex)`` of a local file, read in chunks."""
    md5 = hashlib.md5()
    size = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            md5.update(chunk)
            size += len(chunk)
    return size, md5.hexdigest()


def reuse_local(
    dest: Path, data_root: Path, dataset: str, d: date
) -> tuple[int, str] | None:
    """``(bytes, md5)`` when the local copy is byte-identical to what we pulled.

    Gated on the manifest md5, so a truncated file is fetched again.
    """
    if not dest.is_file():
        return None
    recorded = _manifest_md5(data_root, dataset, d)
    if not recorded:
        return None
    size, actual = _file_md5(dest)
    return (size, actual) if actual == recorded else None


def _download(s3: Any, bucket: str, key: str, dest: Path) -> tuple[int, str]:
    """Download object to ``dest``; returns (bytes, md5_hex)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    md5 = hashlib.md5()
    size = 0
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if _is_auth_error(exc):
            _creds_fail(f"{exc.response.get('Error', {}).get('Code')}: {exc}")
        raise
    body = obj["Body"]
    with open(dest, "wb") as fh:
        while True:
            chunk = body.read(CHUNK)
            if not chunk:
                break
            fh.write(chunk)
            md5.update(chunk)
            size += len(chunk)
    return size, md5.hexdigest()


def _gzip_test(path: Path) -> None:
    """Validate the gzip stream by decompressing it fully (raises on corruption)."""
    with gzip.open(path, "rb") as fh:
        while fh.read(CHUNK):
            pass


def _int_or_none(value: str | None) -> int | None:
    """Parse an integer field, without routing it through a float.

    Never ``int(float(v))``: float64 cannot hold a nanosecond epoch, and the
    low bits are lost silently. See docs/decisions/exact-integer-timestamps.md.
    """
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        # Genuinely fractional (e.g. "1.0"); float is fine at these magnitudes.
        return int(float(value))


def _float_or_none(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def map_row(dataset: str, row: dict[str, str]) -> dict[str, Any]:
    """Map one flat-file CSV row to a clean-schema record (src='flatfile').

    Timestamps are stored exactly as delivered (ns epoch ints, UTC).
    """
    if dataset == "trades_v1":
        return {
            "ticker": row.get("ticker"),
            "price": _float_or_none(row.get("price")),
            "size": _int_or_none(row.get("size")),
            "exchange": _int_or_none(row.get("exchange")),
            "conditions": row.get("conditions") or None,
            "correction": _int_or_none(row.get("correction")),
            "trade_id": row.get("trade_id") or None,
            "sequence_number": _int_or_none(row.get("sequence_number")),
            "sip_timestamp_ns": _int_or_none(row.get("sip_timestamp")),
            "participant_timestamp_ns": _int_or_none(row.get("participant_timestamp")),
            "src": "flatfile",
        }
    # minute_aggs_v1 / day_aggs_v1 share columns
    return {
        "ticker": row.get("ticker"),
        "window_start_ns": _int_or_none(row.get("window_start")),
        "window_end_ns": None,
        "open": _float_or_none(row.get("open")),
        "high": _float_or_none(row.get("high")),
        "low": _float_or_none(row.get("low")),
        "close": _float_or_none(row.get("close")),
        "volume": _float_or_none(row.get("volume")),
        "vwap": _float_or_none(row.get("vwap")),
        "transactions": _int_or_none(row.get("transactions")),
        "src": "flatfile",
    }


_KEEP_RE = r"^O:(" + "|".join(OPTION_ROOTS) + r")\d{6}[CP]\d+$"


def _cast_int_column(col: Any, type_: Any) -> Any:
    """Cast a string column to an integer type the way ``_int_or_none`` does.

    A plain pyarrow cast rejects ``"1.0"``, so a trailing all-zero fraction is
    stripped *textually*: no float touches the digits of a nanosecond epoch.
    Only a genuinely fractional value falls back to float truncation.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    stripped = pc.replace_substring_regex(col, r"\.0*$", "")
    try:
        return stripped.cast(type_)
    except pa.ArrowInvalid:
        return pc.trunc(stripped.cast(pa.float64())).cast(type_)


def _filter_table(path: Path, dataset: str) -> tuple[Any, int, int]:
    """Filter a csv.gz to the allowlisted roots with pyarrow.

    Returns ``(table, rows_in, rows_kept)`` where ``table`` already matches
    ``SCHEMAS[CLEAN_DATASET[dataset]]``.

    Every column is read as a string and cast explicitly, so an empty field
    becomes null as in ``_filter_file``, and a column absent from the file is
    filled with nulls. About ten times faster than that row-by-row path.
    """
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.csv as pacsv

    clean = CLEAN_DATASET[dataset]
    schema = schemas.SCHEMAS[clean]

    with gzip.open(path, "rb") as fh:
        raw = pacsv.read_csv(
            fh,
            read_options=pacsv.ReadOptions(block_size=1 << 24),
            # Everything as string, then cast -- pyarrow's own inference would
            # otherwise decide types per file and drift between days.
            convert_options=pacsv.ConvertOptions(
                column_types=dict.fromkeys(raw_columns(path), pa.string())
            ),
        )
    rows_in = raw.num_rows
    kept = raw.filter(pc.match_substring_regex(raw.column("ticker"), _KEEP_RE))
    rows_kept = kept.num_rows

    # Source column for each schema field; None means "not in the flat file".
    src_col = {
        "sip_timestamp_ns": "sip_timestamp",
        "participant_timestamp_ns": "participant_timestamp",
        "window_start_ns": "window_start",
    }
    arrays = []
    for field in schema:
        if field.name == "src":
            arrays.append(pa.array(["flatfile"] * rows_kept, type=pa.string()))
            continue
        name = src_col.get(field.name, field.name)
        if name not in kept.column_names:
            arrays.append(pa.nulls(rows_kept, type=field.type))
            continue
        col = kept.column(name)
        # "" -> null, matching the row-at-a-time behaviour for every type.
        col = pc.if_else(pc.equal(col, ""), pa.nulls(rows_kept, pa.string()), col)
        if field.type == pa.string():
            arrays.append(col)
        elif pa.types.is_integer(field.type):
            arrays.append(_cast_int_column(col, field.type))
        else:
            arrays.append(col.cast(field.type))
    return pa.Table.from_arrays(arrays, schema=schema), rows_in, rows_kept


def raw_columns(path: Path) -> list[str]:
    """Header names of a gzipped CSV."""
    with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
        return next(csv.reader(fh))


def _filter_file(
    path: Path, dataset: str, limit: int | None
) -> tuple[list[dict[str, Any]], int, int]:
    """Filter a csv.gz row by row to the ``OPTION_ROOTS`` tickers.

    Returns ``(records, rows_in, rows_kept)``. The job itself uses the much
    faster ``_filter_table``; this slower path stays as the reference that
    the tests compare it with.

    ``rows_in`` counts every data row read; ``rows_kept`` counts rows matching
    the ticker roots (``--limit`` only caps how many records are *returned*).
    """
    records: list[dict[str, Any]] = []
    rows_in = 0
    rows_kept = 0
    with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            rows_in += 1
            ticker = row.get("ticker") or ""
            if keep_ticker(ticker):
                rows_kept += 1
                if limit is None or rows_kept <= limit:
                    records.append(map_row(dataset, row))
    return records, rows_in, rows_kept


def _update_manifest(data_root: Path, entry: dict[str, Any]) -> Path:
    """Append/replace an entry in _meta/flatfile_manifest.json (keyed by dataset+date).

    A parallel backfill runs several of these processes, so an ``flock`` on a
    sidecar file serializes the read-modify-write, and a temp-file rename keeps
    unlocked readers (prune_raw.sh, ``reuse_local``) from a half-written file.
    """
    path = landing.meta_path("flatfile_manifest.json", data_root)
    with open(path.with_suffix(".lock"), "a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                manifest = []
            manifest = [e for e in manifest
                        if not (e.get("dataset") == entry["dataset"]
                                and e.get("date") == entry["date"])]
            manifest.append(entry)
            manifest.sort(key=lambda e: (e.get("date", ""), e.get("dataset", "")))
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            tmp.replace(path)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return path


def _pull_dataset(s3: Any, settings: Settings, dataset: str, d: date,
                  logger: JsonlLogger, args: Any) -> PullResult:
    """Pull one dataset for one date; the manifest entry, or why there is none."""
    bucket = settings.massive_s3_bucket
    key = s3_key(dataset, d)
    dest = (Path(settings.data_root) / "raw" / "flatfiles" / dataset
            / f"dt={d.isoformat()}" / f"{d.isoformat()}.csv.gz")

    # Already in the manifest means already landed, so do nothing: reuse_local
    # below skips only the download, and a second parquet would count every row
    # twice. --replace and --force-download rewrite on purpose.
    # See docs/decisions/flatfile-late-publish.md.
    rewriting = (getattr(args, "replace", False)
                 or getattr(args, "force_download", False))
    landed = None if rewriting else _manifest_entry(
        Path(settings.data_root), dataset, d
    )
    if landed is not None:
        logger.log("flatfile_already_landed", dataset=dataset,
                   date=d.isoformat(), rows_kept=landed.get("rows_kept"))
        # Normalised because a hand-edited manifest row is foreign data and
        # _main sums these fields.
        return PullResult(entry={**landed,
                                 "rows_kept": landed.get("rows_kept") or 0,
                                 "bytes": landed.get("bytes") or 0})

    # Decide reuse BEFORE touching S3: filtering bytes already on disk must not
    # depend on the vendor, the credentials, or the object still existing.
    reused = None if getattr(args, "force_download", False) else reuse_local(
        dest, Path(settings.data_root), dataset, d
    )

    if reused is None:
        logger.log("flatfile_head", dataset=dataset, key=key)
        # Only wait for the file the vendor is about to publish (yesterday's),
        # and never in a dry run. The calendar must be the configured root's,
        # the one main() used to pick T-1, or a holiday known only to that root
        # makes T-1 look like an old date.
        wait_for_publish = (
            not args.dry_run
            and d >= previous_trading_day(market_gate.today_et(), settings.data_root)
        )
        miss = _head_with_retry(s3, bucket, key, logger, wait_for_publish)
        if args.dry_run:
            logger.log("flatfile_dry_run", dataset=dataset, key=key,
                       present=miss is None)
            # LATE raises and pings /fail, so a dry run must never return it.
            # ABSENT and NOT_ENTITLED are real findings that exit 0.
            return PullResult(miss=DRY_RUN if miss in (None, LATE) else miss)
        if miss is not None:
            return PullResult(miss=miss)
        size, md5 = _download(s3, bucket, key, dest)
        logger.log("flatfile_downloaded", dataset=dataset, path=str(dest),
                   bytes=size, md5=md5)
        _gzip_test(dest)
        logger.log("flatfile_gzip_ok", dataset=dataset)
    else:
        if args.dry_run:
            logger.log("flatfile_dry_run", dataset=dataset, key=key, reuse=True)
            return PullResult(miss=DRY_RUN)
        size, md5 = reused
        logger.log("flatfile_reused", dataset=dataset, path=str(dest),
                   bytes=size, md5=md5)

    table, rows_in, rows_kept = _filter_table(dest, dataset)
    if args.limit is not None:
        table = table.slice(0, args.limit)

    clean = CLEAN_DATASET[dataset]
    # Write first, then move the old files aside. Never reorder: a failed write
    # must not leave the partition empty.
    # See docs/decisions/write-then-quarantine.md.
    prior = (landing.clean_files(clean, d, JOB, settings.data_root)
             if getattr(args, "replace", False) else [])
    if getattr(args, "replace", False) and clean == RECONCILED_DATASET:
        # reconcile rewrites these same rows under its own name, so replace its
        # file too. Otherwise every row is counted twice.
        prior += landing.clean_files(clean, d, RECONCILE_JOB, settings.data_root)
    clean_path = landing.write_clean_table(
        clean, d, table, job=JOB, data_root=settings.data_root
    )
    if prior:
        moved = landing.quarantine_prior(clean, d, JOB, settings.data_root, only=prior)
        if moved:
            logger.log("flatfile_prior_quarantined", dataset=dataset,
                       files=len(moved), to=str(moved[0].parent))
    logger.log("flatfile_clean_written", dataset=dataset, path=str(clean_path),
               rows_in=rows_in, rows_kept=rows_kept)

    entry = {
        "dataset": dataset,
        "date": d.isoformat(),
        "bytes": size,
        "rows_in": rows_in,
        "rows_kept": rows_kept,
        "md5": md5,
    }
    _update_manifest(Path(settings.data_root), entry)
    return PullResult(entry=entry)


def incomplete_recent_days(
    data_root: Path, before: date, lookback: int = BACKFILL_LOOKBACK
) -> list[tuple[date, list[str]]]:
    """Recent session days the manifest shows as partly landed, oldest first.

    A date with *some* dataset landed was certainly a session, so what is
    missing is a hole. A date with none is ambiguous (a holiday, or a total
    miss) and is left to history_audit.

    ``before`` is exclusive: the caller pulls its own target right after this.
    """
    landed = {ds: manifest_dates(data_root, ds) for ds in DATASETS}
    sessions: set[date] = set()
    for isos in landed.values():
        for iso in isos:
            try:
                sessions.add(date.fromisoformat(iso))
            except ValueError:  # a hand-edited manifest row knows nothing
                continue
    out = []
    for day in sorted(s for s in sessions if s < before)[-lookback:]:
        missing = [ds for ds in DATASETS if day.isoformat() not in landed[ds]]
        if missing:
            out.append((day, missing))
    return out


def _backfill(s3: Any, settings: Settings, before: date,
              logger: JsonlLogger, args: Any,
              errors: list[tuple[str, Exception]] | None = None) -> dict[str, int]:
    """Re-pull datasets missing from recent session days; returns counters.

    Does not raise for a day the vendor never fills: that would fail this job
    forever, and history_audit already alerts on a gap that persists.

    An exception from one (day, dataset) is a bad object or a bug, not a miss.
    It is counted in ``backfill_failed``, appended to ``errors`` as ``(where,
    exception)``, and the sweep goes on; ``_main`` fails the run after the T-1
    pull. Broken S3 keys still exit 3 at once (SystemExit is not caught here).

    Always logs ``flatfile_backfill_swept`` and returns counters, even when it
    finds nothing. The empty dict is reserved for the sweep being *disabled*.
    See docs/decisions/flatfile-late-publish.md.
    """
    days = incomplete_recent_days(Path(settings.data_root), before)
    logger.log("flatfile_backfill_swept", lookback=BACKFILL_LOOKBACK,
               before=before.isoformat(),
               incomplete=[{"date": day.isoformat(), "datasets": missing}
                           for day, missing in days])
    if not days:
        return {"backfilled": 0, "backfill_failed": 0}
    filled = failed = 0
    for day, missing in days:
        for dataset in missing:
            try:
                result = _pull_dataset(s3, settings, dataset, day, logger, args)
            except Exception as exc:  # noqa: BLE001 - one bad object must not stop the T-1 pull
                failed += 1
                error = f"{type(exc).__name__}: {exc}"
                logger.log("flatfile_backfill_failed", dataset=dataset,
                           date=day.isoformat(), reason="error", error=error)
                if errors is not None:
                    errors.append((f"{day.isoformat()} {dataset}", exc))
                continue
            if result.entry is not None:
                filled += 1
                logger.log("flatfile_backfilled", dataset=dataset,
                           date=day.isoformat(), rows_kept=result.entry["rows_kept"])
            else:
                failed += 1
                logger.log("flatfile_backfill_failed", dataset=dataset,
                           date=day.isoformat(), reason=result.miss)
    return {"backfilled": filled, "backfill_failed": failed}


def _main(args: Any, settings: Settings, logger: JsonlLogger) -> dict[str, Any]:
    d = date.fromisoformat(args.date)  # always set: main() injects the default
    s3 = _s3_client(settings)

    # Heal recent partial days before pulling today's. Ordered this way so a
    # backfill still happens on a day the target itself fails.
    backfill_errors: list[tuple[str, Exception]] = []
    swept = (_backfill(s3, settings, d, logger, args, backfill_errors)
             if getattr(args, "backfill", False) and not args.dry_run else {})

    results = [_pull_dataset(s3, settings, ds, d, logger, args) for ds in DATASETS]
    entries = [r.entry for r in results if r.entry is not None]
    late = [ds for ds, r in zip(DATASETS, results, strict=True) if r.miss == LATE]

    summary = {
        "rows": sum(e["rows_kept"] for e in entries),
        "bytes": sum(e["bytes"] for e in entries),
        "datasets_ok": len(entries),
        "datasets_missing": len(DATASETS) - len(entries),
        **swept,
    }
    if late or backfill_errors:
        # Log the counters now: run_job writes job_error, not job_end, on an
        # exception, and they would be lost.
        logger.log("flatfile_summary", date=d.isoformat(), **summary)
        transient = [exc for _, exc in backfill_errors if _is_retryable(exc)]
        if transient and not late:
            # Let run_job retry an S3 blip: T-1 was pulled already, so the retry
            # only repeats the sweep. Not when T-1 is late, which systemd's
            # restart handles.
            raise transient[0]
        problems = []
        if late:
            problems.append(
                f"{len(late)} dataset(s) still unpublished for {d} at "
                f"{RETRY_UNTIL_ET:%H:%M} ET: {', '.join(late)}"
            )
        if backfill_errors:
            # Only the first few: this text becomes the /fail ping body, which
            # has a size limit. Each error is in its flatfile_backfill_failed
            # log event as well.
            shown = "; ".join(f"{where}: {type(exc).__name__}: {exc}"
                              for where, exc in backfill_errors[:MAX_ERRORS_SHOWN])
            more = len(backfill_errors) - MAX_ERRORS_SHOWN
            problems.append(
                f"{len(backfill_errors)} backfill pull(s) raised: {shown}"
                + (f" (+{more} more)" if more > 0 else "")
            )
        raise FlatfilePullError("; ".join(problems))
    return summary


def main(argv: list[str] | None = None) -> int:
    """Entry point; defaults --date to the previous trading day, then run_job."""
    argv = list(argv) if argv is not None else sys.argv[1:]
    argv, force_download = strip_flag(argv, "--force-download")
    argv, replace = strip_flag(argv, "--replace")
    argv, no_backfill = strip_flag(argv, "--no-backfill")
    # "--date=X" is a single argv token; a bare-membership check misses it and
    # the appended default then wins (argparse keeps the last --date).
    explicit_date = any(a == "--date" or a.startswith("--date=") for a in argv)
    if not explicit_date:
        # Use the configured root: this runs before Settings.load(), so a
        # DATA_ROOT that lives only in .env needs config.default_data_root.
        prev = previous_trading_day(market_gate.today_et(), default_data_root())
        argv += ["--date", prev.isoformat()]
    def main_fn(a, st, log):
        a.force_download = force_download
        a.replace = replace
        # The sweep belongs to the unattended T-1 run. An explicit --date is
        # someone working on one specific day, who should not have nine others
        # pulled out from under them.
        a.backfill = not (no_backfill or explicit_date)
        return _main(a, st, log)

    return run_job(JOB, main_fn, argv)  # run_job exits; return is for tests


if __name__ == "__main__":
    sys.exit(main())
