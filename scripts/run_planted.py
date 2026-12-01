"""Run the backup verifier on FIN-04 and the planted-error copies of it.

Run from the repository root:

    python scripts/run_planted.py

Prints one line per file: its name and the failed checks, or PASS.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dishari.verify_backup import verify  # noqa: E402

SOURCE = ROOT / "sources" / "text" / "FIN-04.txt"
FILES = [ROOT / "rules" / "FIN-04.json", *sorted((ROOT / "tests" / "planted").glob("*.json"))]


def results() -> list[tuple[str, list[str]]]:
    source_text = SOURCE.read_text(encoding="utf-8")
    rows = []
    for path in FILES:
        verification = verify(json.loads(path.read_text(encoding="utf-8")), source_text)
        rows.append((path.stem, [c["check"] for c in verification["checks"] if not c["passed"]]))
    return rows


def main() -> None:
    for name, failed in results():
        print(f"{name}: {', '.join(failed) if failed else 'PASS'}")


if __name__ == "__main__":
    main()
