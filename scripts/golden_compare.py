#!/usr/bin/env python3
"""golden_compare.py: prove that a cleanup changed no behaviour.

Two modes, and both compare a base commit with a head:

    venv/bin/python scripts/golden_compare.py prose  main WORKTREE
    venv/bin/python scripts/golden_compare.py golden main WORKTREE

``prose`` is for changes that touch only comments and docs. Python must have
the same syntax tree once docstrings are removed, shell must pretty-print the
same, JSON must parse to the same values, and YAML and unit files must keep
every line that is not a comment.

``golden`` is for code changes. It runs the pricing, signal and ingest
reductions of both commits on the same landed sessions and compares every
value. The tolerance is zero: a value that moves is a behaviour change.

The head can be a commit or ``WORKTREE``, the files on disk now. Landed data
is read and never written. The output holds vendor data, so it stays in
``~/.cache/crack-the-sky/golden`` and must never enter this public repo.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
CACHE = Path.home() / ".cache" / "crack-the-sky" / "golden"
WORKTREE = "WORKTREE"
PACKAGES = ("ingest", "marketdata", "pricing", "signals", "scripts")

# These print their module docstring as --help, so there it is output.
HELP_SCRIPTS = ("scripts/backfill_underlying.py", "scripts/purge_foreign_roots.py")

# Partitions after this date are left out of the frozen root, so a job that
# lands data during a run cannot change one side only.
FREEZE = date(2026, 12, 21)
REDUCTION_DATES = (
    "2024-11-29",  # half day
    "2025-04-04",  # high vol
    "2025-04-07",  # high vol
    "2025-06-20",  # day after a holiday, SPX monthly expiry
    "2026-09-08",  # day after a holiday
    "2026-10-21",  # VIX expiry
    "2026-11-27",  # half day
    "2026-11-30",  # session after a half day
    "2026-12-18",  # SPX monthly expiry
    "2026-12-21",  # normal
)
# The slowest cases, so fewer sessions and one process per root.
SURFACE_DATES = ("2024-11-29", "2025-04-07", "2025-06-20", "2026-11-27", "2026-12-18")
CHAIN_DATES = ("2026-11-27", "2026-12-18", "2026-12-21")
FLATFILE_DATE = "2026-12-21"

# The SVI fit depends on the BLAS thread count; 8 is what cronjob.sh pins.
THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
               "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")


# -- prose mode ---------------------------------------------------------------

def python_shape(source: str) -> str:
    """The syntax tree of ``source`` without docstrings, comments or lines."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and ast.get_docstring(node, clean=False) is not None
        ):
            node.body = node.body[1:]
    return ast.dump(tree, indent=1)


def shell_shape(source: str) -> str:
    """``source`` as bash prints it back. That drops the comments but leaves
    an empty line for each, so empty lines are dropped too."""
    with tempfile.NamedTemporaryFile("w", suffix=".sh") as fh:
        fh.write(source)
        fh.flush()
        done = subprocess.run(["bash", "--pretty-print", fh.name],
                              capture_output=True, text=True, check=True)
    return "\n".join(line for line in done.stdout.splitlines() if line.strip())


def _drop_comment_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _drop_comment_keys(v) for k, v in value.items() if k != "$comment"}
    if isinstance(value, list):
        return [_drop_comment_keys(v) for v in value]
    return value


def json_shape(source: str) -> str:
    return json.dumps(_drop_comment_keys(json.loads(source)), indent=1)


def hash_comment_shape(source: str) -> str:
    """Lines that are neither blank nor a whole-line ``#`` comment."""
    return "\n".join(
        line for line in source.splitlines() if line.strip() and not line.lstrip().startswith("#")
    )


SHAPES: dict[str, Callable[[str], str]] = {
    ".py": python_shape,
    ".sh": shell_shape,
    ".json": json_shape,
    ".yml": hash_comment_shape,
    ".example": hash_comment_shape,
    ".service": hash_comment_shape,
    ".j2": hash_comment_shape,
    ".toml": hash_comment_shape,
}


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args],
                          capture_output=True, text=True, check=True).stdout


def _read(rev: str, path: str) -> str | None:
    """File content at ``rev``, or None when it does not exist there."""
    if rev == WORKTREE:
        file = REPO / path
        return file.read_text(encoding="utf-8") if file.is_file() else None
    done = subprocess.run(["git", "-C", str(REPO), "show", f"{rev}:{path}"],
                          capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def _changed(base: str, head: str) -> list[str]:
    if head == WORKTREE:
        tracked = _git("diff", "--name-only", "--no-renames", base).split()
        return sorted({*tracked, *_git("ls-files", "-o", "--exclude-standard").split()})
    return _git("diff", "--name-only", "--no-renames", base, head).split()


def _show_diff(name: str, old: str, new: str, limit: int = 20) -> None:
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(),
                                 "base", "head", lineterm="", n=1)
    for i, line in enumerate(lines):
        if i >= limit:
            print("    ...")
            return
        print(f"    {name}: {line[:200]}")


def compare_prose(base: str, head: str) -> int:
    failed = 0
    for path in _changed(base, head):
        shape = SHAPES.get(Path(path).suffix)
        if shape is None:
            print(f"text  {path}")
            continue
        old, new = _read(base, path), _read(head, path)
        if old is None or new is None:
            print(f"DIFF  {path} was {'added' if old is None else 'deleted'}")
            failed += 1
            continue
        before, after = shape(old), shape(new)
        if before == after:
            print(f"same  {path}")
        else:
            print(f"DIFF  {path}")
            _show_diff(path, before, after)
            failed += 1
    with tempfile.TemporaryDirectory() as tmp:
        trees = [_export(rev, Path(tmp) / side) for rev, side in ((base, "base"), (head, "head"))]
        for script in HELP_SCRIPTS:
            old, new = (
                subprocess.run([sys.executable, script, "--help"], cwd=tree, env=_env(tree, tree),
                               capture_output=True, text=True, check=True).stdout
                for tree in trees
            )
            if old != new:
                print(f"DIFF  {script} --help")
                _show_diff("--help", old, new)
                failed += 1
    print("prose: identical" if not failed else f"prose: {failed} difference(s)")
    return 1 if failed else 0


# -- golden mode: the two sides -----------------------------------------------

def _export(rev: str, dest: Path) -> Path:
    """Write the code of ``rev`` under ``dest``."""
    dest.mkdir(parents=True)
    if rev == WORKTREE:
        for name in PACKAGES:
            shutil.copytree(REPO / name, dest / name,
                            ignore=shutil.ignore_patterns("__pycache__"))
        return dest
    archive = subprocess.run(["git", "-C", str(REPO), "archive", rev, *PACKAGES],
                             capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    return dest


def _env(tree: Path, root: Path) -> dict[str, str]:
    """A clean environment: no credentials, no .env, code from ``tree``."""
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "PYTHONPATH": str(tree),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DATA_ROOT": str(root),
        "LOG_ROOT": str(root / "logs"),
        "MASSIVE_API_KEY": "offline",
        **dict.fromkeys(THREAD_VARS, "8"),
    }


def freeze_root(source: Path, dest: Path) -> Path:
    """A data root with links to landed partitions and its own ``_meta``."""
    shutil.copytree(source / "_meta", dest / "_meta")
    (dest / "raw").mkdir()
    for dataset in (source / "raw").iterdir():
        (dest / "raw" / dataset.name).symlink_to(dataset)
    # holidays.json lists only the days ahead, so a past half day would replay
    # as a full session. Every sync kept its raw answer; use all of them.
    synced = sorted((source / "raw" / "holidays").glob("dt=*/*.jsonl"))
    lines = {line for path in synced for line in path.read_text(encoding="utf-8").splitlines()}
    (dest / "_meta" / "holidays.json").write_text(
        json.dumps([json.loads(line) for line in sorted(lines)]), encoding="utf-8")
    for dataset in (source / "clean").iterdir():
        target = dest / "clean" / dataset.name
        target.mkdir(parents=True)
        for part in dataset.glob("dt=*"):
            if part.name[3:] <= FREEZE.isoformat():
                (target / part.name).symlink_to(part)
    return dest


def _fingerprint(root: Path) -> str:
    """Names, sizes and times of the partitions the cases read."""
    digest = hashlib.sha256()
    for part in sorted(root.glob("clean/*/dt=*")):
        for file in sorted(part.iterdir()):
            stat = file.stat()
            digest.update(f"{part}/{file.name} {stat.st_size} {stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def compare_golden(base: str, head: str, data_root: Path, workers: int,
                   only: str | None) -> int:
    names = [n for n in cases() if not only or re.search(only, n)]
    CACHE.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="run-", dir=CACHE))
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        root = freeze_root(data_root, Path(tmp) / "data")
        before = _fingerprint(root)
        sides = {}
        for side, rev in (("base", base), ("head", head)):
            sides[side] = _export(rev, Path(tmp) / side)
            (out / side).mkdir()

        def run(job: tuple[str, str]) -> str | None:
            name, side = job
            done = subprocess.run(
                ["nice", "-n", "15", sys.executable, str(Path(__file__).resolve()),
                 "_capture", name, str(root), str(out / side / f"{name}.txt")],
                cwd=root, env=_env(sides[side], root), capture_output=True, text=True, check=False,
            )
            return None if done.returncode == 0 else f"{side} {name}: {done.stderr[-1500:]}"

        # Both sides of one case are neighbours in the queue, so they run
        # close together in time.
        jobs = [(name, side) for name in names for side in ("base", "head")]
        with ThreadPoolExecutor(workers) as pool:
            errors = [e for e in pool.map(run, jobs) if e]
        if _fingerprint(root) != before:
            errors.append("landed data changed during the run; run it again")
    for error in errors:
        print(f"ERROR {error}")
    if errors:
        return 2
    failed = 0
    for name in names:
        old, new = ((out / side / f"{name}.txt").read_text() for side in ("base", "head"))
        print(f"{'same ' if old == new else 'DIFF '} {name} ({len(old.splitlines())} lines)")
        if old != new:
            _show_diff(name, old, new)
            failed += 1
    print(f"output: {out}")
    print("golden: identical" if not failed else f"golden: {failed} case(s) differ")
    return 1 if failed else 0


# -- golden mode: one case, in its own process ----------------------------------

def table_lines(table: Any) -> list[str]:
    """Column names, types and order, the row count, and a hash per column."""
    import pyarrow as pa
    import pyarrow.ipc as ipc

    table = table.combine_chunks()
    lines = [f"rows={table.num_rows}"]
    for field in table.schema:
        sink = pa.BufferOutputStream()
        column = table.select([field.name])
        with ipc.new_stream(sink, column.schema) as writer:
            writer.write_table(column)
        digest = hashlib.sha256(sink.getvalue()).hexdigest()
        lines.append(f"{field.name}: {field.type} nullable={field.nullable} {digest}")
    return lines


def _lines(value: Any) -> list[str]:
    """One line per row or key. ``repr`` of a float is exact, and it shows
    when a type changes, for example from ``float`` to ``np.float64``."""
    if hasattr(value, "schema"):
        return table_lines(value)
    if isinstance(value, dict):
        return [f"{k}: {v!r}" for k, v in value.items()]
    if isinstance(value, list | tuple):
        return [repr(v) for v in value]
    return [repr(value)]


class _ListLogger:
    """Keeps the events that a job would log."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def log(self, event: str, **fields: Any) -> None:
        self.events.append(f"{event} {fields!r}")


def _guard(root: Path) -> None:
    """Refuse network access and any write outside the temporary root."""
    allowed = str(root.resolve().parent.parent)

    def check(path: Any) -> None:
        if path is None or isinstance(path, int):
            return
        real = os.path.realpath(os.fsdecode(path))
        if real != os.devnull and not real.startswith(allowed):
            raise PermissionError(f"golden run tried to write {real}")

    def hook(event: str, args: tuple[Any, ...]) -> None:
        opened_to_write = event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR)
        if opened_to_write or event in ("os.remove", "os.mkdir", "os.rmdir", "os.truncate"):
            check(args[0])
        elif event == "os.rename":
            check(args[0])
            check(args[1])
        elif event == "socket.connect":
            raise PermissionError("golden run tried to use the network")

    import pyarrow.parquet as pq

    def no_write(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("golden run tried to write parquet")

    pq.write_table = no_write
    sys.addaudithook(hook)


def _settings(root: Path) -> Any:
    from ingest.common.config import Settings

    return Settings(massive_api_key="offline", data_root=root)


def _reductions(root: Path, day: str) -> Iterable[tuple[str, Callable[[], Any]]]:
    from pricing import term_structure
    from signals import har_rv, spot

    settings, d = _settings(root), date.fromisoformat(day)
    yield "term_structure", lambda: term_structure.build_for_date(settings, d)
    yield "spot", lambda: spot.build_for_date(settings, d)
    yield "har_rv", lambda: har_rv.build_for_date(settings, d)


def _surface(root: Path, arg: str) -> Iterable[tuple[str, Callable[[], Any]]]:
    from pricing import surface

    day, name = arg.split("/")
    yield "surface", lambda: surface.rows_from_surfaces(
        surface.build_for_date(_settings(root), date.fromisoformat(day), (name,)))


def _chain(root: Path, day: str) -> Iterable[tuple[str, Callable[[], Any]]]:
    from ingest import jobs
    from pricing import drift_check, from_market

    settings, d = _settings(root), date.fromisoformat(day)
    asof = drift_check.cutoff_asof_ns(d, "13:00")

    def drift() -> dict[str, Any]:
        report = drift_check.run_drift(d, r=None, data_root=root).to_dict()
        report.pop("generated_at")
        return report

    def greeks(**kwargs: Any) -> list[str]:
        counts = from_market.ChainCounts()
        table = from_market.greeks_asof(d, data_root=root, uninvertible="skip",
                                        counts=counts, **kwargs)
        return [repr(counts), *table_lines(table)]

    def watchlist() -> list[Any]:
        logger = _ListLogger()
        rows = jobs.compute_watchlist(settings, d, logger)
        return [*logger.events, *rows]

    yield "run_drift", drift
    yield "greeks_european", lambda: greeks(asof_ns=asof, european_iv=True,
                                            moneyness=0.05, spy_american_moneyness=0.0)
    yield "greeks_american", lambda: greeks(asof_ns=asof, moneyness=0.02, max_rows=150)
    yield "greeks_own_stamps", lambda: greeks(moneyness=0.01, max_rows=50, max_trade_age_ns=None)
    yield "watchlist", watchlist


def _flatfile(root: Path, dataset: str) -> Iterable[tuple[str, Callable[[], Any]]]:
    from ingest.jobs import flatfile_pull

    path = next((root / "raw/flatfiles" / dataset / f"dt={FLATFILE_DATE}").glob("*.csv.gz"))

    def filtered() -> list[str]:
        table, rows_in, rows_kept = flatfile_pull._filter_table(path, dataset)
        return [f"in={rows_in} kept={rows_kept}", *table_lines(table)]

    yield "filter_table", filtered


def _audits(root: Path, _arg: str) -> Iterable[tuple[str, Callable[[], Any]]]:
    from ingest import schemas
    from ingest.common.config import Settings
    from ingest.jobs import coverage_audit, history_audit

    settings = _settings(root)

    def history() -> list[Any]:
        logger = _ListLogger()
        statuses, calendar = history_audit.audit_range(
            settings, date(2022, 9, 1), FREEZE, logger, offline=True)
        return [*logger.events, *statuses, *sorted(calendar.items())]

    def coverage() -> list[str]:
        # Free disk space is not a property of the code.
        coverage_audit.check_disk = lambda *_: []
        d = date(2026, 12, 18)
        return coverage_audit._render(
            d, coverage_audit.run_checks(settings, d, _ListLogger())).splitlines()

    yield "history_audit", history
    yield "coverage_audit", coverage
    yield "schemas", lambda: [f"{name}\n{schema}" for name, schema in schemas.SCHEMAS.items()]
    yield "settings", lambda: Settings.load(root / "no.env")


def cases() -> dict[str, tuple[Callable[..., Any], str]]:
    found: dict[str, tuple[Callable[..., Any], str]] = {}
    for day in SURFACE_DATES:
        for name in ("SPXW", "SPX"):
            found[f"surface-{day}-{name}"] = (_surface, f"{day}/{name}")
    for day in CHAIN_DATES:
        found[f"chain-{day}"] = (_chain, day)
    for dataset in ("trades_v1", "minute_aggs_v1", "day_aggs_v1"):
        found[f"flatfile-{dataset}"] = (_flatfile, dataset)
    for day in REDUCTION_DATES:
        found[f"reductions-{day}"] = (_reductions, day)
    found["audits"] = (_audits, "")
    return found


def capture(name: str, root: Path, out: Path) -> int:
    import pricing

    tree = Path(os.environ["PYTHONPATH"])
    if not Path(pricing.__file__).is_relative_to(tree):
        raise SystemExit(f"imported {pricing.__file__}, expected code under {tree}")
    _guard(root)
    build, arg = cases()[name]
    lines: list[str] = []
    for part, call in build(root, arg):
        lines.append(f"== {part}")
        try:
            lines += _lines(call())
        except PermissionError:
            raise
        except Exception as exc:  # noqa: BLE001 - an error is a result that must match too
            lines.append(f"{type(exc).__name__}: {exc}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_capture"]:
        return capture(argv[1], Path(argv[2]), Path(argv[3]))
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("mode", choices=("prose", "golden"))
    ap.add_argument("base", help="commit to compare against, for example main")
    ap.add_argument("head", help=f"commit, or {WORKTREE} for the files on disk")
    ap.add_argument("--data-root", type=Path, default=Path("/data/massive"))
    ap.add_argument("--workers", type=int, default=3,
                    help="cases at once; each fit uses 8 threads (default 3)")
    ap.add_argument("--only", help="regex: run only the matching golden cases")
    args = ap.parse_args(argv)
    if args.mode == "prose":
        return compare_prose(args.base, args.head)
    return compare_golden(args.base, args.head, args.data_root, args.workers, args.only)


if __name__ == "__main__":
    raise SystemExit(main())
