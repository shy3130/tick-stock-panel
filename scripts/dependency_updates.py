"""Switch scheduled checks and Dependabot version PRs together, without GitHub credentials."""

import argparse
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

POLICY = Path(__file__).resolve().parents[1] / ".github/dependabot.yml"
# Edit only the three numeric limits. Remember each configured value while
# paused, without re-serializing YAML or duplicating the policy in this script.
LIMIT = re.compile(
    rb"^    open-pull-requests-limit: (?:([1-9][0-9]*)|0  # resume=([1-9][0-9]*))(?=\r?$)",
    re.MULTILINE,
)


def set_state(action: str) -> str:
    original = POLICY.read_bytes()
    limits = LIMIT.findall(original)
    count = len(re.findall(rb"^  - package-ecosystem:", original, re.MULTILINE))
    if not limits or len(limits) != count:
        raise ValueError("Check the open-pull-requests-limit entries in .github/dependabot.yml")
    states = {"on" if active else "off" for active, _ in limits}
    if len(states) != 1:
        raise ValueError("Inconsistent dependency update limits in .github/dependabot.yml")
    current = states.pop()
    if action == "status" or action == current:
        return current

    def replace(match: re.Match) -> bytes:
        active, saved = match.groups()
        value = saved if action == "on" else b"0  # resume=" + active
        return b"    open-pull-requests-limit: " + value

    with TemporaryDirectory(dir=POLICY.parent) as folder:
        temporary = Path(folder) / POLICY.name
        temporary.write_bytes(LIMIT.sub(replace, original))
        shutil.copymode(POLICY, temporary)
        temporary.replace(POLICY)
    return action


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("status", "on", "off"), default="status")
    try:
        print(set_state(parser.parse_args().action))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
