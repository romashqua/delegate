#!/usr/bin/env python3
"""Entry point: delegate status | ps | cloud | ask | run | answer | auto | merge | clean | stats | ui."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from localai.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
