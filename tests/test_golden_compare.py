"""The cleanup check itself: it must pass a comment edit and fail a code edit."""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pyarrow as pa
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "golden_compare.py"


@pytest.fixture(scope="module")
def golden():
    spec = importlib.util.spec_from_file_location("golden_compare", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[spec.name]


PY = '"""Doc."""\n\ndef f(x):\n    """Old."""\n    # why\n    return x + 1\n'


def test_python_ignores_comments_and_docstrings(golden):
    edited = '"""New doc."""\ndef f(x):\n    """New."""\n    return x + 1\n'
    assert golden.python_shape(PY) == golden.python_shape(edited)


@pytest.mark.parametrize("old, new", [("x + 1", "1 + x"), ("def f(x)", "def f(x, y=0)")])
def test_python_sees_code_changes(golden, old, new):
    assert golden.python_shape(PY) != golden.python_shape(PY.replace(old, new))


def test_python_keeps_a_string_that_is_not_a_docstring(golden):
    assert golden.python_shape("x = 'a'\n") != golden.python_shape("x = 'b'\n")


def test_shell_ignores_comments_only(golden):
    sh = "# why\nset -u\necho \"# not a comment\"\n"
    assert golden.shell_shape(sh) == golden.shell_shape(sh.replace("# why\n", ""))
    assert golden.shell_shape(sh) != golden.shell_shape(sh.replace("# not", "not"))


@pytest.mark.parametrize("literal", ["cat <<'EOF'\nfirst\n\nlast\nEOF\n", 'x="first\n\nlast"\n'])
def test_shell_keeps_an_empty_line_inside_a_literal(golden, literal):
    assert golden.shell_shape(literal) != golden.shell_shape(literal.replace("\n\n", "\n"))


def test_shell_ignores_an_empty_line_between_commands(golden):
    sh = "f() {\n    # why\n\n    echo a\n}\n\nf\n"
    assert golden.shell_shape(sh) == golden.shell_shape("f() {\n    echo a\n}\nf\n")


def test_json_ignores_comment_keys_only(golden):
    assert golden.json_shape('{"$comment": "a", "b": 1}') == golden.json_shape('{"b": 1}')
    assert golden.json_shape('{"b": 1}') != golden.json_shape('{"b": 2}')


def test_unit_files_keep_every_setting(golden):
    unit = "# why\n[Service]\nNice=10\n"
    assert golden.hash_comment_shape(unit) == "[Service]\nNice=10"


def test_unit_files_keep_what_only_looks_like_a_comment(golden):
    shape = golden.hash_comment_shape
    # An empty line after a backslash ends the command.
    assert shape("ExecStart=a \\\n\n  b\n") != shape("ExecStart=a \\\n  b\n")
    assert "{% if x %}" in shape("# {% if x %}\nNice=10\n# {% endif %}\n")
    assert "{{ item.unit }}" in shape("# journalctl -u {{ item.unit }}\nNice=10\n")


def test_shell_refuses_a_script_that_contains_the_marker(golden):
    with pytest.raises(ValueError, match="already contains"):
        golden.shell_shape(f"cat <<EOF\n{golden.EMPTY_LINE}\nEOF\n")


YML = "# why\non: push  # when\nrun: |\n  cat <<EOF\n  # payload\n\n  EOF\n"


def test_yaml_ignores_comments_only(golden):
    shape = golden.yaml_shape
    assert shape(YML) == shape(YML.replace("# why\n", "").replace("  # when", ""))
    # Inside a block scalar, "#" and an empty line are part of the value.
    assert shape(YML) != shape(YML.replace("# payload", "# other"))
    assert shape(YML) != shape(YML.replace("\n\n", "\n"))


@pytest.mark.parametrize("old, new", [
    ("a: 1\n", 'a: "1"\n'),
    ("a: 1\n", "a: 1\na: 1\n"),
    ("a: x\n", "a: !unsafe x\n"),
    ("a: [b, c]\n", "a: [[b], c]\n"),
    ("a: [{b: c}]\n", "a: [b, c]\n"),
    ("a: !unsafe {b: c}\n", "a: !unsafe [b, c]\n"),
])
def test_yaml_sees_a_changed_type_key_tag_or_level(golden, old, new):
    assert golden.yaml_shape(old) != golden.yaml_shape(new)


def test_toml_ignores_comments_only(golden):
    toml = '# why\n[a]\nb = """\n# payload\n\nlast"""\n'
    assert golden.toml_shape(toml) == golden.toml_shape(toml.replace("# why\n", ""))
    assert golden.toml_shape(toml) != golden.toml_shape(toml.replace("# payload", "# other"))
    assert golden.toml_shape(toml) != golden.toml_shape(toml.replace("\n\n", "\n"))


@pytest.mark.parametrize("path, old, new", [
    ("requirements.txt", b"# why\nscipy==1.0\n", b"scipy==1.1\n"),
    ("deploy/ansible/inventory_local.ini", b"[box]\na\n", b"[box]\nb\n"),
    ("tests/fixtures/new.xml", b"<a> </a>", b"<a></a>"),
    ("a/file/with/no_suffix", b"\xff\n", b"\xff\r\n"),
])
def test_a_file_that_is_not_a_document_is_compared(golden, path, old, new):
    assert not path.endswith(golden.DOCUMENTS)
    assert golden.prose_shape(path, old) == golden.prose_shape(path, old)
    assert golden.prose_shape(path, old) != golden.prose_shape(path, new)


def test_every_tracked_file_has_a_shape(golden):
    for path in golden._git("ls-files").splitlines():
        if not path.endswith(golden.DOCUMENTS) and (golden.REPO / path).is_file():
            golden.prose_shape(path, (golden.REPO / path).read_bytes())


def test_only_must_match_a_case(golden, tmp_path, capsys):
    # The data root does not exist: the check comes before any work.
    argv = ["golden", "HEAD", "HEAD", "--only", "reductoins", "--data-root", str(tmp_path / "no")]
    assert golden.main(argv) == 2
    printed = capsys.readouterr().out
    assert "matches no case" in printed
    assert "identical" not in printed


def test_a_relative_data_root_gives_links_that_resolve(golden, tmp_path, monkeypatch):
    day = "dt=2026-12-21"
    (tmp_path / "data/_meta").mkdir(parents=True)
    (tmp_path / "data/raw/flatfiles").mkdir(parents=True)
    (tmp_path / "data/clean/bars" / day).mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    root = golden.freeze_root(Path("data"), tmp_path / "cache" / "frozen")
    assert (root / "raw/flatfiles").is_dir()
    assert (root / "clean/bars" / day).is_dir()


def _run_golden(golden, monkeypatch, tmp_path, outputs):
    """``compare_golden`` with one case whose two sides wrote ``outputs``."""
    def fake_run(cmd, **_kwargs):
        out = Path(cmd[-1])
        out.write_text(outputs[out.parent.name])
        return golden.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(golden, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(golden, "cases", lambda: {"one": (None, "")})
    monkeypatch.setattr(golden, "freeze_root", lambda _source, dest: dest)
    monkeypatch.setattr(golden, "_export", lambda _rev, dest: dest)
    monkeypatch.setattr(golden.subprocess, "run", fake_run)
    return golden.compare_golden("a", "b", tmp_path, 1, None)


@pytest.mark.parametrize("base, head, code", [
    ("== p\n1\n", "== p\n1\n", 0),
    ("== p\n1\n", "== p\n2\n", 1),
    ("== p\n!! raised KeyError: 1\n", "== p\n1\n", 1),
    ("== p\n!! raised KeyError: 1\n", "== p\n!! raised KeyError: 1\n", 2),
])
def test_the_same_error_on_both_sides_is_not_a_match(
        golden, monkeypatch, tmp_path, capsys, base, head, code):
    assert _run_golden(golden, monkeypatch, tmp_path, {"base": base, "head": head}) == code
    assert ("golden: identical" in capsys.readouterr().out) == (code == 0)


def test_the_audit_case_sees_data_that_the_report_leaves_out(golden, monkeypatch, tmp_path):
    from ingest.jobs import coverage_audit

    monkeypatch.setattr(coverage_audit, "check_disk", coverage_audit.check_disk)

    def captured(gap, status="PASS"):
        checks = [coverage_audit.Check("sweeps", status, "421/421", {"max_gap_s": gap})]
        monkeypatch.setattr(coverage_audit, "run_checks", lambda *_: checks)
        return dict(golden._audits(tmp_path, ""))["coverage_audit"]()

    assert captured(60) == captured(60)
    assert captured(60) != captured(61)
    # The events that the job logs are part of the output, also on a red day.
    assert any("max_gap_s" in line for line in captured(60, "FAIL"))
    monkeypatch.setattr(golden._ListLogger, "log", lambda *_a, **_k: None)
    assert not any("max_gap_s" in str(line) for line in captured(60))


def test_table_lines_see_one_ulp_a_type_and_the_column_order(golden):
    table = pa.table({"a": [1.0, None], "b": [1, 2]})
    same = golden.table_lines(table)
    assert same == golden.table_lines(pa.concat_tables([table.slice(0, 1), table.slice(1)]))
    nudged = pa.table({"a": [math.nextafter(1.0, 2.0), None], "b": [1, 2]})
    assert golden.table_lines(nudged) != same
    assert golden.table_lines(table.select(["b", "a"])) != same
    assert golden.table_lines(table.set_column(1, "b", pa.array([1, 2], pa.int32()))) != same


def test_every_case_has_its_own_name(golden):
    assert len(golden.cases()) == (
        2 * len(golden.SURFACE_DATES) + len(golden.CHAIN_DATES)
        + len(golden.REDUCTION_DATES) + 4
    )
