"""兼容入口：等价于 ``python -m data``。

    .venv\\Scripts\\python.exe run_sync.py sync --chunk 300
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from data.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
