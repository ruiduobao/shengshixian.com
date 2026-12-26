#!/usr/bin/env python3
"""Isolated-mode entry point for the SOP v5 fast-lane helper.

Runs under ``python -I -B`` without PYTHONPATH: inserts only sop_guard's own
``src`` directory (resolved relative to this script) and invokes
``sop_guard.fastlane.main``.

Examples (placeholders):
  python -I -B fastlane_sop.py scan --ledger <ledger-leaf> --atlas <atlas-p0-leaf> --out <new-dir>
  python -I -B fastlane_sop.py lane-a-sample --input <queue.jsonl> --batch-manifest-sha256 <sha>
"""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE / "sop_guard" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sop_guard.fastlane import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
