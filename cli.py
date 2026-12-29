#!/usr/bin/env python3
"""Plugin entry script for Sagittarius CLI commands."""

import sys

from adapters.cli import main

if __name__ == "__main__":
    sys.exit(main())
