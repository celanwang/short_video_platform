import os
from pathlib import Path


EXPOSURE_POLICY = {"version": "visible-v1", "min_ratio": 0.5, "continuous_ms": 1000}


def data_dir():
    return Path(os.environ.get("PLAYER_DATA_DIR", "var")).resolve()
