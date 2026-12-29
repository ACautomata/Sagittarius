#!/usr/bin/env python3
"""Plugin SessionStart hook entry script for architecture and guard rule injection."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.sessionstart import main

if __name__ == "__main__":
    sys.exit(main())
