"""Compare /api/overview before and after the in-memory summaries, on the full snapshot.

Loads the handler of the baseline commit next to the current one, sends both the same
filters in alternating order and checks that the answers are equal. Products with equal
revenue may swap places: the baseline had no rule for ties.

    python scripts/benchmark_overview.py [--data PATH_TO_CHECKOUT_WITH_DATA] [--random 80]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import random
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

import duckdb
from fastapi.encoders import jsonable_encoder

import meridian.api as current

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "10b36f0"


def load_baseline():
    source = subprocess.check_output(["git", "show", f"{BASELINE}:src/meridian/api.py"], cwd=ROOT)
    path = Path(tempfile.mkdtemp()) / "baseline_api.py"
    path.write_bytes(source)
    spec = importlib.util.spec_from_file_location("meridian.baseline_api", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def timed(module, filters):
    started = time.perf_counter()
    body = jsonable_encoder(module.overview(*filters))
    return body, (time.perf_counter() - started) * 1000


def same(before, after):
    """Equal apart from the order, and the cut at 15, of products with the same revenue."""
    if any(before[key] != after[key] for key in before if key != "products"):
        return False
    old, new = ([p["net_recorded_gbp"] for p in body["products"]] for body in (before, after))
    if old != new:
        return False
    lowest = old[-1] if old else None
    keep = lambda body: {p["stock_code"]: (p["net_recorded_gbp"], p["positive_units"]) for p in body["products"] if p["net_recorded_gbp"] != lowest}
    return keep(before) == keep(after)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=ROOT)
    parser.add_argument("--random", type=int, default=80)
    options = parser.parse_args()
    baseline = load_baseline()
    for module in (baseline, current):
        module.ROOT, module.DATA, module.RUNTIME = options.data, options.data / "data", options.data / "runtime"
    current.local_snapshot(current.snapshot()[0])
    _, first_ms = timed(current, (None, None, None))

    named = {"no filter": (None, None, None), "country=France": ("France", None, None),
             "2011-01-01 to 2011-06-30": (None, date(2011, 1, 1), date(2011, 6, 30))}
    results = {}
    for name, filters in named.items():
        pairs = [(timed(baseline, filters), timed(current, filters)) for _ in range(9)]
        assert all(same(old[0], new[0]) for old, new in pairs), name
        old_ms, new_ms = (statistics.median(pair[i][1] for pair in pairs) for i in (0, 1))
        results[name] = {"before_p50_ms": round(old_ms, 1), "after_p50_ms": round(new_ms, 1), "speedup": round(old_ms / new_ms, 1)}

    rng, first_day = random.Random(20261231), date(2009, 12, 1)
    countries = timed(current, (None, None, None))[0]["filters"]["countries"]
    old_times, new_times = [], []
    for _ in range(options.random):
        start = first_day + timedelta(rng.randrange(730))
        filters = (rng.choice([None, *countries]), start if rng.random() < .7 else None,
                   start + timedelta(rng.choice([0, 1, 7, 40, 300])) if rng.random() < .7 else None)
        (old, old_ms), (new, new_ms) = timed(baseline, filters), timed(current, filters)
        assert same(old, new), filters
        old_times.append(old_ms)
        new_times.append(new_ms)
    old_ms, new_ms = statistics.median(old_times), statistics.median(new_times)
    results[f"{options.random} random filters"] = {"before_p50_ms": round(old_ms, 1), "after_p50_ms": round(new_ms, 1), "speedup": round(old_ms / new_ms, 1)}

    record = {"recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "baseline_commit": BASELINE, "duckdb": duckdb.__version__,
              "snapshot_id": current.snapshot()[0].name, "scope": "handler and JSON encoding in one process on one laptop; no HTTP or Docker",
              "first_request_including_build_ms": round(first_ms, 1), "results_equal": True, "endpoints": results}
    (ROOT / "evidence" / "benchmark-overview.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
