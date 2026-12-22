"""``message-reader-skill-path``: print the folder of the ``message-reader`` skill of these readers.

An installed tool carries the skill inside the package (``force-include`` in pyproject.toml), so a
link to the printed folder follows every reinstall. A working tree has no packaged copy and prints
the checkout's ``skills/message-reader/``.
"""

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    argparse.ArgumentParser(description="Print the folder of the message-reader skill.").parse_args(argv)
    package = Path(__file__).resolve().parent
    for parent in (package, package.parent):
        skill = parent / "skills" / "message-reader"
        if (skill / "SKILL.md").is_file():
            print(skill)
            return 0
    print(f"error: no SKILL.md of the message-reader skill beside {package}; reinstall the tool", file=sys.stderr)
    return 1
