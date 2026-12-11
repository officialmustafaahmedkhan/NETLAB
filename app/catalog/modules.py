from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

DATA_DIR = Path(__file__).resolve().parent / "data"


@lru_cache(maxsize=1)
def load_modules() -> Dict[str, dict]:
    path = DATA_DIR / "modules.json"
    with path.open("r", encoding="utf-8") as f:
        items = json.load(f)
    return {m["id"]: m for m in items}


def list_modules() -> List[dict]:
    return list(load_modules().values())


def get_module(module_id: str) -> Optional[dict]:
    return load_modules().get(module_id)
