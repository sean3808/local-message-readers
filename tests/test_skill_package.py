"""The message-reader skill ships in the installed package, and a release checks that it arrived intact."""

import importlib.util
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
