from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_FIXTURES_DIR = _PROJECT_ROOT / "tests" / "fixtures"


@lru_cache(maxsize=16)
def load_fixture_json(filename: str) -> Any:
    """Load deterministic offline JSON fixture data from tests/fixtures/<filename>."""
    path = _FIXTURES_DIR / filename
    if not path.is_file():
        raise FileNotFoundError(
            f"Offline fixture file not found at {path}. Ensure tests/fixtures/{filename} is present."
        )
    return json.loads(path.read_text(encoding="utf-8"))
