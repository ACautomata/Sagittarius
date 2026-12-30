#!/usr/bin/env python3
"""Plugin PreToolUse hook entry script for Agent delegation isolation gate."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.agent_pretooluse import main

if __name__ == "__main__":
    sys.exit(main())
