#!/usr/bin/env python3
"""Global CLI launcher for the Antigravity resident /iterate self-iteration engine."""

from __future__ import annotations

import sys
from pathlib import Path

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from auto_iterate.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
