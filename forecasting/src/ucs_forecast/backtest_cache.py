"""Best-effort storage of the latest rolling window of predictions per device."""

from __future__ import annotations

import json
import os
from functools import cache
from hashlib import sha256
from http.client import HTTPException
from importlib.metadata import version
from inspect import signature
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

from . import data, models


@cache
def model_fingerprint() -> str:
    # Include hard-coded hyperparameters, feature engineering and library defaults.
    digest = sha256()
    for module in (models, data):
        digest.update(Path(module.__file__).read_bytes())
    for dependency in ("numpy", "pandas", "scipy", "scikit-learn", "statsmodels"):
        digest.update(version(dependency).encode() + b"\0")
    return digest.hexdigest()


class BacktestCache:
    @classmethod
    def open(
        cls, device_id: str, rows: list[tuple[int, float]], model_version: str
    ) -> BacktestCache | None:
        if not os.getenv("FORECAST_CACHE_URL") and os.getenv("FORECAST_CACHE_DIR") == "":
            return None
        try:
            return cls(device_id, rows, model_version)
        except (OSError, RuntimeError, ImportError, ValueError, TypeError, OverflowError):
            return None

    def __init__(self, device_id: str, rows: list[tuple[int, float]], model_version: str):
        device = sha256(device_id.encode()).hexdigest()
        url = os.getenv("FORECAST_CACHE_URL")
        self.url = f"{url}/{device}" if url else None
        directory = os.getenv("FORECAST_CACHE_DIR", "~/.cache/ucs-forecast")
        self.path = Path(directory).expanduser() / f"{device}.json"
        self.rows = np.array(rows, dtype=[("timestamp", "<i8"), ("kwh", "<f8")])
        candidates = [
            (name, getattr(fn, "__qualname__", type(fn).__qualname__), str(signature(fn)))
            for name, fn in models.MODELS.items()
        ]
        self.config = json.dumps((device, model_version, model_fingerprint(), candidates)).encode()
        self.previous = self._read()
        self.current = {}

    def _read(self) -> dict:
        try:
            if self.url:
                with urlopen(self.url, timeout=2) as response:
                    raw = response.read()
            else:
                raw = self.path.read_bytes()
            snapshot = json.loads(raw)
            entries = snapshot["entries"]
            checksum = sha256(json.dumps(entries, allow_nan=False).encode()).hexdigest()
            if isinstance(entries, dict) and snapshot["sha256"] == checksum:
                return entries
        except (OSError, HTTPException, ValueError, TypeError, KeyError, RecursionError):
            pass
        return {}

    def _key(self, history: pd.Series, target: pd.Series) -> str:
        origin = pd.Timestamp(target.index[0])
        end = origin.value // 1_000_000_000 + len(target) * 3600
        digest = sha256(self.config)
        digest.update(json.dumps((origin.isoformat(), len(history), len(target))).encode())
        # Include raw intervals even if a correction preserves the hourly sum.
        digest.update(self.rows[self.rows["timestamp"] < end].tobytes())
        for series in (history, target):
            digest.update(pd.DatetimeIndex(series.index).asi8.tobytes())
            digest.update(series.to_numpy(dtype="<f8").tobytes())
        return digest.hexdigest()

    def predict(self, history: pd.Series, target: pd.Series) -> dict[str, np.ndarray]:
        key = self._key(history, target)
        entry = self.previous.get(key)
        if isinstance(entry, dict) and entry.keys() == models.MODELS.keys():
            try:
                values = {name: np.asarray(pred, dtype=float) for name, pred in entry.items()}
                if all(v.shape == (len(target),) and np.isfinite(v).all() for v in values.values()):
                    self.current[key] = entry
                    return values
            except (ValueError, TypeError, OverflowError):
                pass
        values = {name: fn(history) for name, fn in models.MODELS.items()}
        self.current[key] = {name: pred.tolist() for name, pred in values.items()}
        return values

    def save(self) -> None:
        if self.current == self.previous:
            return
        try:
            checksum = sha256(json.dumps(self.current, allow_nan=False).encode()).hexdigest()
            raw = json.dumps({"sha256": checksum, "entries": self.current}).encode()
            if self.url:
                with urlopen(Request(self.url, data=raw, method="PUT"), timeout=2):
                    return
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.path.parent) as temp:
                snapshot = Path(temp) / self.path.name
                snapshot.write_bytes(raw)
                snapshot.replace(self.path)
        except (OSError, HTTPException, ValueError):
            pass
