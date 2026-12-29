"""Compatibility entry point; all production logic lives in scripts/."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

if __name__ == "__main__":
    from scripts.production import main
    main()
