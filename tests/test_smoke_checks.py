"""Fictional-data checks for smoke-test failure reporting."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

MARKER = "PRIVATE_MARKER_93d1"
HELPERS = Path(__file__).parent


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("check(False, 'identified check')", "identified check"),
        ("raise ValueError(secret)", "unexpected ValueError at line"),
        ("raise SystemExit(secret)", "unexpected SystemExit at line"),
        ("parse_output('messages', 7, secret)", "messages: exit 7"),
    ],
)
def test_failure_hides_data(tmp_path, body, expected):
    source = f'''from smoke_checks import check, counts_only, parse_output
@counts_only
def test_example():
    secret = "{MARKER}"
    {body}
'''
    result = run_generated(tmp_path, source)
    assert result.returncode != 0
    assert expected in result.stdout
    assert MARKER not in result.stdout + result.stderr


def test_fixture_exception_hides_data(tmp_path):
    source = f'''import pytest
from smoke_checks import counts_only
@pytest.fixture(scope="module")
@counts_only
def sensitive_fixture(tmp_path_factory):
    secret = "{MARKER}"
    raise ValueError(secret)
def test_example(sensitive_fixture):
    pass
'''
    result = run_generated(tmp_path, source)
    assert result.returncode != 0
    assert "unexpected ValueError at line" in result.stdout
    assert MARKER not in result.stdout + result.stderr


def test_wrapped_fixture_passes_arguments_and_result(tmp_path):
    source = '''import pytest
from smoke_checks import counts_only
@pytest.fixture(scope="module")
@counts_only
def shared_value(tmp_path_factory):
    return tmp_path_factory.mktemp("example").name
@counts_only
def test_example(shared_value):
    if not shared_value.startswith("example"):
        raise ValueError("fixture result was lost")
'''
    result = run_generated(tmp_path, source)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_check_lines_distinguish_shared_helper_callers(tmp_path):
    source = '''from smoke_checks import check, counts_only
def shared():
    check(False, "same check")
@counts_only
def test_first():
    shared()
@counts_only
def test_second():
    shared()
'''
    result = run_generated(tmp_path, source)
    assert result.returncode != 0
    assert "same check (lines 6, 3)" in result.stdout
    assert "same check (lines 9, 3)" in result.stdout


def test_check_lines_distinguish_direct_checks(tmp_path):
    source = '''from smoke_checks import check, counts_only
@counts_only
def test_first():
    check(False, "same check")
@counts_only
def test_second():
    check(False, "same check")
'''
    result = run_generated(tmp_path, source)
    assert result.returncode != 0
    assert "same check (lines 4)" in result.stdout
    assert "same check (lines 7)" in result.stdout


def test_wrapped_test_print_is_visible_with_capture_disabled(tmp_path):
    source = '''from smoke_checks import counts_only
@counts_only
def test_example():
    print("safe summary: 3 databases")
'''
    result = run_generated(tmp_path, source, "-s")
    assert result.returncode == 0
    assert "safe summary: 3 databases" in result.stdout


def test_in_process_output_is_discarded(tmp_path):
    source = f'''import logging
import sys
import warnings
from smoke_checks import counts_only, silence_private_output, check
@counts_only
def test_example():
    with silence_private_output():
        print("{MARKER}")
        print("{MARKER}", file=sys.stderr)
        logging.error("{MARKER}")
        logging.log(100, "{MARKER}")
        warnings.warn("{MARKER}")
    check(False, "output check identified")
'''
    result = run_generated(tmp_path, source)
    assert result.returncode != 0
    assert "output check identified" in result.stdout
    assert MARKER not in result.stdout + result.stderr


FICTIONAL_TEAMS = {
    "test_normalisation_plain_text_and_links", "test_normalisation_mentions",
    "test_normalisation_image_placeholder", "test_normalisation_quoted_attribution",
    "test_normalisation_quoted_display_name_filtered", "test_normalisation_forwarded_attribution",
    "test_normalisation_file_attachments", "test_normalisation_edited_vs_skypeeditedid_only",
    "test_normalisation_deleted_residue", "test_normalisation_system_events",
    "test_quote_author_no_fallback_to_arbitrary_bold", "raw_fixtures",
}


def guard_errors(source, filename):
    tree = ast.parse(source)
    errors = []
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            parent = parents[node]
            while not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                parent = parents[parent]
            if not (filename == "test_teams_smoke.py" and getattr(parent, "name", None) in FICTIONAL_TEAMS):
                errors.append(f"bare assert in {getattr(parent, 'name', 'module')}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fictional = filename == "test_teams_smoke.py" and node.name in FICTIONAL_TEAMS
            decorators = [d.func if isinstance(d, ast.Call) else d for d in node.decorator_list]
            fixture = any(isinstance(d, ast.Attribute) and d.attr == "fixture" for d in decorators)
            if not fictional and (node.name.startswith("test_") or fixture):
                if not any(isinstance(d, ast.Name) and d.id == "counts_only" for d in decorators):
                    errors.append(f"missing wrapper on {node.name}")
    return errors


@pytest.mark.parametrize("filename", ["test_line_smoke.py", "test_teams_smoke.py", "test_wechat_smoke.py"])
def test_smoke_files_have_safe_checks(filename):
    source = (HELPERS / filename).read_text(encoding="utf-8")
    assert guard_errors(source, filename) == []


def test_guard_rejects_regressions():
    source = (HELPERS / "test_line_smoke.py").read_text(encoding="utf-8")
    assert any("bare assert" in e for e in guard_errors(source.replace("    check(", "    assert True\n    check(", 1), "test_line_smoke.py"))
    assert any("missing wrapper" in e for e in guard_errors(source.replace("@counts_only\n", "", 1), "test_line_smoke.py"))


def run_generated(tmp_path, source, *options):
    (tmp_path / "test_generated.py").write_text(source, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(HELPERS), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", "--showlocals", *options, str(tmp_path / "test_generated.py")],
        capture_output=True, encoding="utf-8", errors="replace", env=env, check=False,
    )
