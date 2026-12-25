import json
from collections import Counter
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import numpy as np
import pytest

from ucs_forecast import models, publish


@pytest.fixture
def rows():
    start = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp())
    rng = np.random.default_rng(1)
    return [
        (
            start + i * 900,
            2.5 * max(0, np.sin((i // 4 % 24 - 6) * np.pi / 12)) * rng.uniform(0.6, 1),
        )
        for i in range(15 * 96)
    ]


@pytest.fixture(autouse=True)
def cache_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("FORECAST_CACHE_URL", raising=False)
    monkeypatch.setenv("FORECAST_CACHE_DIR", str(tmp_path))
    return tmp_path


def forecast(rows, device="meter"):
    result = publish.build_forecast(device, rows)
    assert result is not None
    return {k: v for k, v in result.items() if k not in ("id", "generatedAt")}


def test_consecutive_days_match_uncached_including_final_fit(rows, cache_dir, monkeypatch):
    fits = Counter()
    predictions = []
    scored = []
    mae = publish.mae

    def record_scores(actual, predicted):
        scored.append(predicted.tobytes())
        return mae(actual, predicted)

    monkeypatch.setattr(publish, "mae", record_scores)

    def spy_fit(cls):
        original = cls.fit

        def counted(self, *args, **kwargs):
            fits[cls] += 1
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cls, "fit", counted)

    def spy_model(name, fn):
        def counted(history):
            predictions.append((name, len(history)))
            return fn(history)

        monkeypatch.setitem(publish.MODELS, name, counted)

    for cls in (models.SARIMAX, models.HistGradientBoostingRegressor):
        spy_fit(cls)
    for name, fn in publish.MODELS.items():
        spy_model(name, fn)

    def run(data, origins):
        fits.clear()
        predictions.clear()
        scored.clear()
        result = forecast(data)
        assert result["modelName"] == "Gradient Boosting"
        assert fits[models.SARIMAX] == origins
        assert fits[models.HistGradientBoostingRegressor] == origins + 1
        assert len(predictions) == origins * 3 + 1
        assert predictions[-1] == ("gradient_boosting", len(data) // 4 - 1)
        assert len(scored) == len(publish.MODELS)
        return result, scored.copy()

    yesterday = rows[:-96]
    with monkeypatch.context() as uncached:
        uncached.setenv("FORECAST_CACHE_DIR", "")
        first = run(yesterday, 3)
        second = run(rows, 3)
    assert not list(cache_dir.iterdir())
    assert run(yesterday, 3) == first
    assert list(cache_dir.iterdir())
    assert run(rows, 1) == second
    assert run(rows, 0) == second


@pytest.fixture
def calls(monkeypatch):
    lengths = []

    def predict(history):
        lengths.append(len(history))
        return np.repeat(history.mean(), 24)

    for name in publish.MODELS:
        monkeypatch.setitem(publish.MODELS, name, predict)
    return lengths


@pytest.mark.parametrize(
    ("day", "misses"),
    [(0, [11, 12, 13]), (12, [12, 13]), (13, [13]), (14, [])],
)
def test_corrections_invalidate_only_affected_origins(rows, calls, day, misses, monkeypatch):
    forecast(rows)
    calls.clear()
    i = day * 96 + 48
    timestamp, value = rows[i]
    rows[i] = (timestamp, value + 0.5)
    corrected = forecast(rows)
    assert calls == [d * 24 for d in misses for _ in publish.MODELS] + [359]
    monkeypatch.setenv("FORECAST_CACHE_DIR", "")
    assert corrected == forecast(rows)


def test_even_a_backfill_preserving_hourly_totals_invalidates(rows, calls):
    forecast(rows)
    calls.clear()
    rows.insert(1, (rows[0][0] + 1, 0.0))
    forecast(rows)
    assert len(calls) == 10


def test_device_and_version_are_isolated(rows, calls, monkeypatch):
    forecast(rows)
    calls.clear()
    forecast(rows, "other")
    assert len(calls) == 10
    calls.clear()
    monkeypatch.setattr(publish, "MODEL_VERSION", "2.0.0")
    forecast(rows)
    assert len(calls) == 10


def test_corrupt_cache_is_replaced_and_unwritable_cache_is_optional(
    rows, calls, cache_dir, monkeypatch
):
    expected = forecast(rows)
    (path,) = cache_dir.iterdir()
    for broken in (b"not json", b"[]", path.read_bytes().replace(b"0", b"1")):
        path.write_bytes(broken)
        calls.clear()
        assert forecast(rows) == expected
        assert len(calls) == 10
        calls.clear()
        assert forecast(rows) == expected
        assert calls == [359]
    monkeypatch.setenv("FORECAST_CACHE_DIR", str(path))
    calls.clear()
    assert forecast(rows) == expected
    assert len(calls) == 10


def test_container_round_trips_device_snapshot(rows, calls, cache_dir, monkeypatch):
    storage = {}

    class Store(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path in storage else 404)
            self.end_headers()
            self.wfile.write(storage.get(self.path, b""))

        def do_PUT(self):
            storage[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Store) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            monkeypatch.setenv("FORECAST_CACHE_URL", f"http://127.0.0.1:{server.server_port}")
            expected = forecast(rows)
            calls.clear()
            assert forecast(rows) == expected
            assert calls == [359]
            (body,) = storage.values()
            assert json.loads(body)
            assert not list(cache_dir.iterdir())
        finally:
            server.shutdown()
            thread.join()


def test_changed_model_configuration_invalidates(rows, calls, monkeypatch):
    forecast(rows)
    calls.clear()

    def revised_model(history, scale=0.75):
        calls.append(len(history))
        return np.repeat(history.mean() * scale, 24)

    monkeypatch.setitem(publish.MODELS, "sarima", revised_model)
    forecast(rows)
    assert len(calls) == 10


def test_failed_replace_preserves_previous_snapshot(rows, calls, cache_dir, monkeypatch):
    previous = forecast(rows[:-96])
    (path,) = cache_dir.iterdir()
    snapshot = path.read_bytes()

    def interrupted(*args):
        raise OSError("failed rename")

    monkeypatch.setattr("os.replace", interrupted)
    forecast(rows)
    assert list(cache_dir.iterdir()) == [path]
    assert path.read_bytes() == snapshot
    calls.clear()
    assert forecast(rows[:-96]) == previous
    assert calls == [335]
