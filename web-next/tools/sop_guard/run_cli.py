#!/usr/bin/env python3
"""Isolated-mode bootstrap for the sop_guard CLI.

Runs under ``python -I -B`` without relying on PYTHONPATH: it inserts only
the package's own ``src`` directory (resolved relative to this script) and
then invokes ``sop_guard.cli.main``.

Examples (paths are placeholders; substitute your own evidence roots):
  python -I -B run_cli.py demo --root <evidence-dir>
  python -I -B run_cli.py verify --root <evidence-dir>
  python -I -B run_cli.py verify --root <evidence-dir> \
      --manifest <evidence-dir>/sha256-manifest.json --manifest-sha256 <pinned-sha256>
"""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sop_guard.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
