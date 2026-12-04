#!/usr/bin/env python3
"""One-shot: mark Excel journal project 3265457 as «Ответ получен».

Does NOT call Google Sheets — local Excel only.
Path: RESPONSE_JOURNAL env or data/response_journal.xlsx.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.journal.writer import JournalWriter

PID = "3265457"
STATUS = "Ответ получен"
RESULT = "Ответ заказчика в inbox joomartmoldokanov (demo → Notebook Собеседование)"


def _journal_path() -> Path:
    env = (os.environ.get("RESPONSE_JOURNAL") or "").strip()
    if env:
        return Path(env)
    return ROOT / "data" / "response_journal.xlsx"


def main() -> int:
    path = _journal_path()
    if not path.exists():
        print(f"journal_missing path={path}")
        return 1
    writer = JournalWriter(path)
    ok = writer.update_status_by_project_id(
        PID,
        status=STATUS,
        result=RESULT,
    )
    print(f"project_id={PID} status={STATUS!r} changed={ok} path={path}")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
