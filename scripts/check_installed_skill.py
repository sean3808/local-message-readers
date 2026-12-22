"""Check that an installed ``message-reader`` skill folder is the one of the checkout's HEAD.

    python scripts/check_installed_skill.py <installed skill folder> [--repo <checkout>]

The installed files must be exactly those HEAD tracks under ``skills/message-reader/``, each with the
SHA-256 of the working-tree file (not of the git blob: with ``core.autocrlf`` the two differ in line
endings, and the package is built from the working tree). The checkout's skill folder must also not
differ from HEAD. Exit code 1 lists the files that fail. CI and ``scripts/release.ps1`` run this.
"""

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

SKILL = "skills/message-reader"


def git_paths(repo: Path, command: str, *args: str) -> list[str]:
    """The NUL-separated entries a git command prints for the skill folder."""
    result = subprocess.run(["git", "-C", str(repo), command, "-z", *args, "--", SKILL], capture_output=True, check=True)
    return [entry for entry in result.stdout.decode("utf-8").split("\0") if entry]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def problems(repo: Path, installed: Path) -> list[str]:
    changed = git_paths(repo, "status", "--porcelain", "--untracked-files=all", "--no-renames")
    found = [f"differs from HEAD in the checkout: {entry[3:]}" for entry in changed]
    tracked = {
        name.removeprefix(f"{SKILL}/")
        for name in git_paths(repo, "ls-tree", "-r", "--name-only", "HEAD")
    }
    if not tracked:
        found.append(f"HEAD tracks no file under {SKILL}/")
    present = {path.relative_to(installed).as_posix() for path in installed.rglob("*") if path.is_file()}
    found += [f"missing from the installed skill: {name}" for name in sorted(tracked - present)]
    found += [f"not in HEAD but installed: {name}" for name in sorted(present - tracked)]
    for name in sorted(tracked & present):
        source = repo / SKILL / name
        if source.is_file() and digest(source) != digest(installed / name):
            found.append(f"installed content differs: {name}")
    return found


def main(argv: list[str] | None = None) -> int:
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Compare an installed message-reader skill with HEAD.")
    parser.add_argument("installed", type=Path, help="installed skill folder (message-reader-skill-path)")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    found = problems(args.repo, args.installed)
    for line in found:
        print(line, file=sys.stderr)
    if found:
        return 1
    print("installed message-reader skill matches HEAD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
