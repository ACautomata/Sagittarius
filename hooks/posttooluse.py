#!/usr/bin/env python3
"""Plugin PostToolUse hook entry script for Python rule injection."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.posttooluse import main

if __name__ == "__main__":
    sys.exit(main())
