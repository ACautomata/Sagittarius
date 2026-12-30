#!/usr/bin/env python3
"""Plugin PostToolUse Bash hook entry script for AI review auto-registration."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.prreview import main

if __name__ == "__main__":
    sys.exit(main())
