"""Fictional-data checks for smoke-test failure reporting."""

import ast
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from line_smoke_download import saved_candidates, verify_downloads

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


def fictional_download(content, *, code=0, status="resolved", reason="resolved"):
    """A download that writes content as the copy, the way `line-reader download` reports it."""

    def download(message, dest):
        item = {"status": status, "reason": reason}
        if status == "resolved":
            (dest / f"{MARKER}.pdf").write_bytes(content)
            item["name"] = f"{MARKER}.pdf"
        return code, {"items": [item]}

    return download


def saved_file(tmp_path):
    path = tmp_path / "saved.pdf"
    path.write_bytes(b"fictional saved content")
    return {"file": [({"id": "m1"}, str(path))], "image": []}


def test_download_check_passes_on_an_identical_copy(tmp_path, capsys):
    verify_downloads(tmp_path, saved_file(tmp_path), fictional_download(b"fictional saved content"))
    assert "file: 1 with a saved file, tried 1, verified 1" in capsys.readouterr().out


def test_download_check_fails_when_the_copy_differs(tmp_path, capsys):
    with pytest.raises(pytest.fail.Exception) as failure:
        verify_downloads(tmp_path, saved_file(tmp_path), fictional_download(b"something else"))
    assert "'different': 1" in str(failure.value)
    assert MARKER not in str(failure.value) + capsys.readouterr().out


def test_download_check_fails_when_no_saved_file_can_be_downloaded(tmp_path):
    download = fictional_download(b"", code=1, status="not_found", reason="file_missing")
    with pytest.raises(pytest.fail.Exception, match="not_found/file_missing"):
        verify_downloads(tmp_path, saved_file(tmp_path), download)


def test_download_check_skips_without_a_saved_file(tmp_path):
    with pytest.raises(pytest.skip.Exception, match="download not verified"):
        verify_downloads(tmp_path, {"file": [], "image": []}, fictional_download(b""))


def test_saved_candidates_take_the_saved_copies_of_files_and_images(tmp_path):
    saved = tmp_path / "saved.pdf"
    saved.write_bytes(b"fictional saved content")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE _message (_id, _chatId, _from, _createdTime, _contentType, _contentMetadata, _contentInfo)"
    )
    size = json.dumps({"FILE_SIZE": str(saved.stat().st_size)})
    rows = {
        "saved": ("file", {"downloadedPath": str(saved)}, size),
        "photo": ("image", {"downloadedPath": str(saved)}, size),
        "gone": ("file", {"downloadedPath": str(tmp_path / "gone.pdf")}, size),
        "sent-only": ("file", {"originalPath": str(saved)}, size),
        # The reader refuses these copies, and may use the original of a sent file instead
        "edited": ("file", {"downloadedPath": str(saved), "originalPath": str(saved)}, json.dumps({"FILE_SIZE": "1"})),
        "unknown-size": ("file", {"downloadedPath": str(saved)}, None),
    }
    for message_id, (kind, info, metadata) in rows.items():
        conn.execute(
            "INSERT INTO _message VALUES (?, 'chat', '', 0, ?, ?, ?)",
            (message_id, {"file": 14, "image": 1}[kind], metadata, json.dumps(info)),
        )
    messages = [{"id": message_id, "conversation_id": "chat", "type": kind} for message_id, (kind, _, _) in rows.items()]
    found = saved_candidates(conn, messages)
    conn.close()
    assert [(message["id"], path) for message, path in found["file"]] == [("saved", str(saved))]
    assert [(message["id"], path) for message, path in found["image"]] == [("photo", str(saved))]


def test_line_smoke_without_a_conversation_id_skips_naming_both_keys(tmp_path):
    settings = tmp_path / "local-app-data" / "local-message-readers" / "settings.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text("[smoke]\nline = true\n", encoding="utf-8")
    env = {**os.environ, "LOCALAPPDATA": str(tmp_path / "local-app-data"), "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "base"), str(HELPERS / "test_line_smoke.py")],
        capture_output=True, encoding="utf-8", errors="replace", env=env, check=False,
    )
    assert result.returncode == 0, result.stdout
    assert "3 skipped" in result.stdout
    assert "line = true" in result.stdout
    assert "line_conversation_id" in result.stdout
