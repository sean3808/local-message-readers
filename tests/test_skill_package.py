"""The message-reader skill ships in the installed package, and a release checks that it arrived intact."""

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from readers import skill_path

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "scripts" / "check_installed_skill.py"


def test_working_tree_prints_the_checkout_skill(capsys: pytest.CaptureFixture[str]) -> None:
    assert skill_path.main([]) == 0
    assert capsys.readouterr().out == f"{ROOT / 'skills' / 'message-reader'}\n"


def test_skill_frontmatter_values_need_no_yaml_quoting() -> None:
    """An unquoted value with ": " in it is a YAML error, and a strict loader then drops the description."""
    lines = (ROOT / "skills" / "message-reader" / "SKILL.md").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "---"
    fields = dict(line.split(": ", 1) for line in lines[1 : lines.index("---", 1)])
    assert fields["name"] == "message-reader"
    assert fields["description"].strip()
    assert [key for key, value in fields.items() if ": " in value or " #" in value] == []


FULL_LINK = re.compile(r"""https://[^\s<>()\[\]`"']+""")
# a Markdown link to a full URL may show the document's path, name or ADR number as its text
NAMED_FULL_LINK = re.compile(r"\[`?(?:[\w./\\-]+(?:\.md|/)|ADR-\d+)`?\]\(https://[^\s()]+\)")
ROOT_DOCS = "|".join(re.escape(doc.name) for doc in ROOT.glob("*.md"))
NEEDS_A_CLONE = re.compile(
    r"<repo>"
    r"|\bADR-\d+"
    r"|(?<![\w-])docs[/\\]"
    rf"|(?<![\w./\\-])(?:\.{{0,2}}[/\\])*(?:{ROOT_DOCS})(?![\w-])"
)


def lines_needing_a_clone(skill_text: str) -> list[str]:
    """The lines of SKILL.md that only make sense inside a clone of this repository."""
    return [
        f"line {number}: {line}"
        for number, line in enumerate(skill_text.splitlines(), 1)
        if NEEDS_A_CLONE.search(FULL_LINK.sub("", NAMED_FULL_LINK.sub("", line)))
    ]


@pytest.mark.parametrize(
    "line",
    [
        "Run `uv run --project <repo> teams-reader recent`.",
        "This is settled in ADR-0042.",
        "See docs/adr/0042-invented.md.",
        "See docs/adr/ for the reasons.",
        "Read `docs/line-reader.md` first.",
        "Read ./docs/line-reader.md first.",
        "Read ../../docs/line-reader.md first.",
        "Read [the guide](docs/teams-reader.md).",
        "Read [the guide](../../docs/teams-reader.md#exit-codes).",
        "Installation is in README.md.",
        "Follow AGENTS.md.",
        "See [the introduction](../../README.zh-TW.md).",
        "See [the vocabulary](/GLOSSARY.md).",
        "See <https://example.com/guide> and docs/line-reader.md.",
        "[online](https://example.com/docs/a.md), local: <repo>",
        r"Read docs\line-reader.md first.",
        r"Read ..\..\docs\line-reader.md first.",
        r"Installation is in ..\..\README.md.",
        "[run <repo> docs/a.md](https://example.com/docs/a.md)",
    ],
)
def test_a_line_that_needs_a_clone_is_named(line: str) -> None:
    assert lines_needing_a_clone(f"# Invented\n\n{line}\n") == [f"line 3: {line}"]


@pytest.mark.parametrize(
    "line",
    [
        "See https://github.com/invented/project/blob/main/docs/line-reader.md for details.",
        "See [the guide](https://github.com/invented/project/blob/main/docs/line-reader.md).",
        "Contract: https://github.com/invented/project/blob/main/docs/adr/0042-invented.md",
        "See [the decision](https://github.com/invented/project/blob/main/docs/adr/0042-invented.md#why).",
        "Install as in <https://github.com/invented/project/blob/main/README.md>.",
        "Maintenance: read `references/maintenance.md`.",
        "See [docs/line-reader.md](https://github.com/invented/project/blob/main/docs/line-reader.md).",
        "See [`README.md`](https://github.com/invented/project/blob/main/README.md).",
        "See [docs/adr/](https://github.com/invented/project/tree/main/docs/adr).",
        "See [ADR-0042](https://github.com/invented/project/blob/main/docs/adr/0042-invented.md).",
    ],
)
def test_a_line_that_works_without_a_clone_is_accepted(line: str) -> None:
    assert lines_needing_a_clone(line) == []


def test_skill_works_without_a_clone() -> None:
    """references/maintenance.md is not checked: its steps need a clone."""
    text = (ROOT / "skills" / "message-reader" / "SKILL.md").read_text(encoding="utf-8")
    assert lines_needing_a_clone(text) == []


def installed_module(site: Path):
    """skill_path as it sits in an installed package."""
    package = site / "readers"
    package.mkdir(parents=True)
    shutil.copy(ROOT / "readers" / "skill_path.py", package)
    spec = importlib.util.spec_from_file_location("installed_skill_path", package / "skill_path.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_installed_package_prints_the_packaged_skill(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    module = installed_module(tmp_path)
    packaged = tmp_path / "readers" / "skills" / "message-reader"
    packaged.mkdir(parents=True)
    (packaged / "SKILL.md").write_text("invented", encoding="utf-8")
    assert module.main([]) == 0
    assert capsys.readouterr().out == f"{packaged.resolve()}\n"


def test_missing_skill_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert installed_module(tmp_path).main([]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "SKILL.md" in captured.err


def git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=Invented", "-c", "user.email=invented@example.com"]
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)


@pytest.fixture
def release(tmp_path: Path) -> tuple[Path, Path]:
    """A clean checkout with CRLF working files, and a faithful installed copy of its skill."""
    repo = tmp_path / "repo"
    skill = repo / "skills" / "message-reader"
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"main\r\nfile\r\n")
    (skill / "references" / "maintenance.md").write_bytes(b"reference\r\n")
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "true")  # the check's own git calls read it too
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "invented")
    installed = tmp_path / "installed"
    shutil.copytree(skill, installed)
    return repo, installed


def check(repo: Path, installed: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECK), str(installed), "--repo", str(repo)],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )


def test_check_passes_on_the_release_skill(release: tuple[Path, Path]) -> None:
    result = check(*release)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("damage", "named"),
    [
        (lambda installed: (installed / "references" / "maintenance.md").unlink(), "references/maintenance.md"),
        (lambda installed: (installed / "extra.md").write_bytes(b"x"), "extra.md"),
        (lambda installed: (installed / "SKILL.md").write_bytes(b"main\nfile\n"), "SKILL.md"),
    ],
    ids=["missing", "extra", "changed"],
)
def test_check_fails_on_a_different_installed_skill(release: tuple[Path, Path], damage, named: str) -> None:
    repo, installed = release
    damage(installed)
    result = check(repo, installed)
    assert result.returncode == 1 and named in result.stderr


@pytest.mark.parametrize("name", ["SKILL.md", "untracked.md"])
def test_check_fails_when_the_checkout_skill_differs_from_head(release: tuple[Path, Path], name: str) -> None:
    repo, installed = release
    (repo / "skills" / "message-reader" / name).write_bytes(b"edited\r\n")
    (installed / name).write_bytes(b"edited\r\n")
    result = check(repo, installed)
    assert result.returncode == 1
    assert f"differs from HEAD in the checkout: skills/message-reader/{name}" in result.stderr
