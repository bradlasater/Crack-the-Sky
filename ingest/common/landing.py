"""Landing-zone writers: raw JSONL/bytes payloads and clean parquet.

Layout under ``DATA_ROOT`` (env var, default ``/data/massive``)::

    raw/{dataset}/dt={YYYY-MM-DD}/{job}-{epoch_ms}.jsonl   (append)
    clean/{dataset}/dt={YYYY-MM-DD}/{job}-{epoch_ms}.parquet
    _meta/{name}

Clean writes are projected onto ``ingest.schemas.SCHEMAS[dataset]``: extra
record keys are dropped, missing keys become null. PyArrow is only required
for :func:`write_clean`; raw writers work without it.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

from ingest import schemas


def _schema(dataset: str) -> Any:
    if dataset not in schemas.SCHEMAS:
        raise ValueError(
            f"unknown dataset {dataset!r}; known: {sorted(schemas.SCHEMAS)}"
        )
    return schemas.SCHEMAS[dataset]


def _data_root(data_root: str | os.PathLike[str] | None = None) -> Path:
    if data_root is not None:
        return Path(data_root)
    return Path(os.environ.get("DATA_ROOT", "/data/massive"))


def _epoch_ms() -> int:
    return int(time.time() * 1000)


def _unique_clean_path(out_dir: Path, job: str) -> Path:
    """A parquet path in ``out_dir`` that no file already occupies.

    Names carry a millisecond stamp, so two writes to one partition inside the
    same millisecond produce the same name and the second silently overwrites
    the first -- measured at roughly even odds for back-to-back writes, which
    is what made ``test_quarantine_prior_moves_not_deletes`` flaky.

    Nudging the stamp forward is the fix that keeps the name's *shape*.
    Readers parse the final ``-``-separated token as an integer stamp
    (``coverage_audit._sweep_stamps``, ``catalog.files_by_underlying``), so a
    ``-2`` style suffix would be misread as an underlying, and moving to
    microseconds would break sweep-gap arithmetic against the millisecond-named
    files already on disk.
    """
    stamp = _epoch_ms()
    while (path := out_dir / f"{job}-{stamp}.parquet").exists():
        stamp += 1
    return path


def _write_parquet_atomic(table: Any, out_dir: Path, job: str) -> Path:
    """Write ``table`` as a new ``{job}-{epoch_ms}.parquet``; returns the path.

    Readers load every ``*.parquet`` in a partition, so a crash in the middle
    of a write used to leave a broken file that made every later read of that
    day raise. The table goes to a hidden temporary name that does not end in
    ``.parquet``, so no reader picks it up, and then appears under its final
    name in one step.

    That step is a hard link, not ``os.replace``. The name is picked before
    the write (so the stamp is the start time, as before), and a write can
    take a while. If another writer lands the same name meanwhile,
    ``os.replace`` would overwrite its file without an error; ``os.link``
    fails instead, and the stamp moves on. quarantine_prior already relies on
    hard links under DATA_ROOT.
    """
    import pyarrow.parquet as pq

    path = _unique_clean_path(out_dir, job)
    tmp = out_dir / f".{job}-{uuid.uuid4().hex}.tmp"
    try:
        pq.write_table(table, tmp)
        while True:
            try:
                os.link(tmp, path)
                return path
            except FileExistsError:
                path = _unique_clean_path(out_dir, job)
    finally:
        tmp.unlink(missing_ok=True)


def write_raw(
    dataset: str,
    dt: date | str,
    records: Iterable[dict[str, Any]],
    job: str,
    data_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Append records as JSON Lines to the raw landing zone; returns the path.

    Appends when the file already exists (same epoch-ms or rerun).
    """
    day = dt.isoformat() if isinstance(dt, date) else str(dt)
    out_dir = _data_root(data_root) / "raw" / dataset / f"dt={day}"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{job}-{_epoch_ms()}.jsonl"
    payload = "".join(json.dumps(r, default=str) + "\n" for r in records).encode("utf-8")
    with open(path, "ab") as fh:
        fh.write(payload)
    return path


def write_raw_text(
    dataset: str,
    dt: date | str,
    text: str | bytes,
    job: str,
    ext: str = "txt",
    data_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Land a vendor payload verbatim; returns the path.

    ``write_raw`` JSON-encodes an iterable of records, which silently turns a
    string into one JSON line per character. Payloads that are already a
    document -- Flex XML, for instance -- need to land byte-for-byte, because
    the raw zone is the record of truth and is never rewritten.
    """
    day = dt.isoformat() if isinstance(dt, date) else str(dt)
    out_dir = _data_root(data_root) / "raw" / dataset / f"dt={day}"
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = ext.lstrip(".")
    # Nudge the stamp on a same-millisecond collision rather than overwrite:
    # the raw zone is the record of truth and is never rewritten. Each
    # candidate is claimed with exclusive create ('xb') -- an exists-check
    # followed by 'wb' would let a concurrent writer's payload be truncated.
    payload = text if isinstance(text, bytes) else text.encode("utf-8")
    stamp = _epoch_ms()
    while True:
        path = out_dir / f"{job}-{stamp}.{ext}"
        try:
            with open(path, "xb") as fh:
                fh.write(payload)
            return path
        except FileExistsError:
            stamp += 1


def write_clean(
    dataset: str,
    dt: date | str,
    records: Iterable[dict[str, Any]],
    job: str,
    data_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Write records as a schema-projected parquet file; returns the path.

    Records may carry extra keys (dropped) and may omit keys (written null).
    Requires pyarrow; raises ImportError with a clear message otherwise.
    """
    if schemas.pa is None:  # pragma: no cover - only on pyarrow-less hosts
        raise ImportError(
            "pyarrow is required for clean parquet writes; "
            "install it (pip install -r requirements.txt)"
        )
    schema = _schema(dataset)
    projected = [
        {field.name: rec.get(field.name) for field in schema} for rec in records
    ]
    table = schemas.pa.Table.from_pylist(projected, schema=schema)

    day = dt.isoformat() if isinstance(dt, date) else str(dt)
    out_dir = _data_root(data_root) / "clean" / dataset / f"dt={day}"
    out_dir.mkdir(parents=True, exist_ok=True)
    return _write_parquet_atomic(table, out_dir, job)


def write_clean_table(
    dataset: str,
    dt: date | str,
    table: Any,
    job: str,
    data_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Write an already-schema-matching pyarrow Table; returns the path.

    ``write_clean`` projects a list of dicts, which means materialising every
    row in Python. Callers that already filtered columnar (flatfile_pull) skip
    that entirely.
    """
    schema = _schema(dataset)
    if not table.schema.equals(schema):
        raise ValueError(
            f"table schema does not match SCHEMAS[{dataset!r}]:\n"
            f"  got:      {table.schema}\n  expected: {schema}"
        )
    day = dt.isoformat() if isinstance(dt, date) else str(dt)
    out_dir = _data_root(data_root) / "clean" / dataset / f"dt={day}"
    out_dir.mkdir(parents=True, exist_ok=True)
    return _write_parquet_atomic(table, out_dir, job)


def clean_files(
    dataset: str,
    dt: date | str,
    job: str,
    data_root: str | os.PathLike[str] | None = None,
) -> list[Path]:
    """This job's existing clean output for one partition."""
    day = dt.isoformat() if isinstance(dt, date) else str(dt)
    part = _data_root(data_root) / "clean" / dataset / f"dt={day}"
    if not part.is_dir():
        return []
    return sorted(part.glob(f"{job}-*.parquet"))


def _quarantine_candidates(dest: Path, name: str) -> Iterator[Path]:
    """Destination paths under ``dest`` for ``name``, first-free-first.

    Quarantining the same partition twice (a second refilter, or a reconcile
    rerun) produces same-named sources, and ``Path.replace`` would silently
    overwrite the earlier quarantined file -- the very data the move exists
    to keep recoverable. The stamp token is nudged forward rather than given
    a ``-2`` suffix, for the same reason ``_unique_clean_path`` does: readers
    parse the final ``-``-separated token as an integer stamp.

    Callers must claim each candidate atomically (``quarantine_prior`` uses
    ``os.link``): an exists-check followed by a rename is a TOCTOU pair, and
    two processes can pick the same free candidate -- different jobs flock on
    different files but can touch the same partition.
    """
    yield dest / name
    stem, dot, suffix = name.partition(".")
    prefix, sep, stamp = stem.rpartition("-")
    base = int(stamp) if sep and stamp.isdigit() else None
    n = 1
    while True:
        bumped = f"{prefix}-{base + n}" if base is not None else f"{stem}-{n}"
        yield dest / (bumped + dot + suffix) if dot else dest / bumped
        n += 1


def quarantine_prior(
    dataset: str,
    dt: date | str,
    job: str,
    data_root: str | os.PathLike[str] | None = None,
    only: list[Path] | None = None,
) -> list[Path]:
    """Move this job's earlier output for a partition aside; returns the paths.

    Re-filtering a partition writes a NEW timestamped file, so the previous
    one would remain and be double-counted by a whole-partition read. Moving
    rather than deleting keeps the old output recoverable under
    ``_quarantine/`` -- the raw payload is still on disk either way, but a
    rename is free and a delete is not reversible.

    ``only`` restricts the move to an explicit list of paths. That is how a
    caller quarantines what existed *before* a write it has already confirmed
    succeeded, without sweeping away the file it just wrote. Quarantining
    first and writing second would leave the partition with no data at all if
    the write failed -- during a long refilter, disk exhaustion does exactly
    that, and the loop would move on to the next date none the wiser.

    Append-only datasets (``decision_log``) refuse this path: moving the prior
    file would overwrite the decision history the warehouse is required to keep.
    """
    if dataset in schemas.APPEND_ONLY_DATASETS:
        raise ValueError(
            f"{dataset} is append-only; quarantine_prior would overwrite history"
        )
    day = dt.isoformat() if isinstance(dt, date) else str(dt)
    root = _data_root(data_root)
    sources = only if only is not None else clean_files(dataset, day, job, data_root)
    dest = root / "_quarantine" / "refilter" / dataset / f"dt={day}"
    moved: list[Path] = []
    for path in sources:
        if not path.is_file():
            continue
        dest.mkdir(parents=True, exist_ok=True)
        # Claim the target with an atomic hard link, retrying the next
        # candidate on FileExistsError, and unlink the source only once the
        # link has landed -- a check-then-rename pair would let a concurrent
        # quarantine overwrite the file this one just placed. Source and
        # destination both live under DATA_ROOT, so they share a filesystem
        # and hard links are always available.
        for target in _quarantine_candidates(dest, path.name):
            try:
                os.link(path, target)
            except FileExistsError:
                continue
            path.unlink()
            moved.append(target)
            break
    return moved


def _is_own_clean_file(path: Path, job: str) -> bool:
    """True when ``path`` is named exactly ``{job}-{epoch_ms}.parquet``.

    ``clean_files`` globs ``{job}-*.parquet``, and that also matches a longer
    job name that starts with this one (``dividends_sync`` matches
    ``dividends_sync-SPY-<ms>.parquet``). A replace must never move another
    job's or another ticker's file aside, so it checks the full name.
    """
    stamp = path.name.removeprefix(f"{job}-").removesuffix(".parquet")
    return path.name == f"{job}-{stamp}.parquet" and stamp.isascii() and stamp.isdigit()


def replace_clean(
    dataset: str,
    dt: date | str,
    records: Iterable[dict[str, Any]],
    job: str,
    data_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Write this job's output for one partition, replacing its earlier output.

    ``write_clean`` adds a new file on every run, so a retry or a second run
    for the same day leaves two files, and a whole-partition read returns
    every row twice. This snapshots the job's files, writes the new one, and
    only then quarantines the snapshot. The order matters: quarantining first
    would leave the partition empty if the write failed.
    """
    if dataset in schemas.APPEND_ONLY_DATASETS:
        # Check before the write: quarantine_prior would refuse after it, and
        # the new file would already be on disk next to the old one.
        raise ValueError(f"{dataset} is append-only; it cannot be replaced")
    prior = [
        p for p in clean_files(dataset, dt, job, data_root)
        if _is_own_clean_file(p, job)
    ]
    path = write_clean(dataset, dt, records, job, data_root)
    if prior:
        quarantine_prior(dataset, dt, job, data_root, only=prior)
    return path


def meta_path(name: str, data_root: str | os.PathLike[str] | None = None) -> Path:
    """Return ``{DATA_ROOT}/_meta/{name}``, creating the _meta directory."""
    base = _data_root(data_root) / "_meta"
    base.mkdir(parents=True, exist_ok=True)
    return base / name
