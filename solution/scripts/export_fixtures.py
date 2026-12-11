"""Regenerate ``fixtures/*.json`` from the canonical machine catalogue.

The JSON files are the *shared* definition consumed by the app (via ``app/resources.py``),
by the tests (structure parity) and by the README generator.  They are produced here from
``machines.py`` rather than hand-written so the two can never drift: if someone edits a
transition, they run this script and the fixture diff shows up in review.

Usage
-----
    python scripts/export_fixtures.py          # rewrite fixtures/
    python scripts/export_fixtures.py --check  # exit 1 if fixtures are stale (CI gate)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # allow running from anywhere
    sys.path.insert(0, str(ROOT))

from machines import MACHINES  # noqa: E402  (path bootstrap must come first)

FIXTURE_DIR = ROOT / "fixtures"

#: machine name -> fixture file name
FIXTURE_FILES = {
    "sop_improvement_proposal": "sop_proposal.json",
    "podcast_episode": "podcast_episode.json",
    "payment_plan_invoice": "payment_plan_invoice.json",
    "payment_plan_status": "payment_plan_status.json",
    "sop_sla_snapshot": "sla_snapshot.json",
}


def render(machine_name: str) -> str:
    """Return the pretty-printed JSON fixture text for ``machine_name``."""
    machine = MACHINES[machine_name]
    payload = machine.to_dict()
    payload["_comment"] = (
        "自动生成，请勿手工编辑；修改 machines.py 后运行 scripts/export_fixtures.py"
    )
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Write (or verify) every fixture file and return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify without writing")
    args = parser.parse_args(argv)

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    stale: list[str] = []
    for machine_name, filename in FIXTURE_FILES.items():
        target = FIXTURE_DIR / filename
        text = render(machine_name)
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current != text:
            stale.append(filename)
            if not args.check:
                target.write_text(text, encoding="utf-8", newline="\n")
    if args.check:
        if stale:
            print(f"stale fixtures: {stale}", file=sys.stderr)
            return 1
        print("fixtures up to date")
        return 0
    print(f"wrote {len(FIXTURE_FILES)} fixtures; changed: {stale or 'none'}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
