"""Public application build metadata shared by backend features."""
from __future__ import annotations

import json
import re

from . import config


def app_version() -> str:
    try:
        version = json.loads((config.ROOT / "frontend/package.json").read_text(encoding="utf-8"))["version"]
        if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version):
            return version
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "unknown"
