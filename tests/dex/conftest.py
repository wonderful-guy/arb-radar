"""Lets the DEX tests import their shared helpers. Written by Roman Baranov."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
