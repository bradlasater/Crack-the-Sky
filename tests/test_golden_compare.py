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


def test_json_ignores_comment_keys_only(golden):
    assert golden.json_shape('{"$comment": "a", "b": 1}') == golden.json_shape('{"b": 1}')
    assert golden.json_shape('{"b": 1}') != golden.json_shape('{"b": 2}')


def test_unit_files_keep_every_setting(golden):
    unit = "# why\n[Service]\nNice=10\n"
    assert golden.hash_comment_shape(unit) == "[Service]\nNice=10"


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
