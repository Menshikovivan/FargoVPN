"""Only valid readings from the most recent hour enter the dashboard and monitoring."""
from contextlib import closing
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sqlite3

SOURCE = Path(__file__).resolve().parents[1] / "app" / "services" / "panel_metrics.py"
SPEC = spec_from_file_location("_metrics_seed_551", SOURCE)
metrics = module_from_spec(SPEC)
SPEC.loader.exec_module(metrics)
NOW = int(datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc).timestamp())


def history(rows):
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE metrics(id INTEGER PRIMARY KEY, created_at, cpu, ram, disk, net_in, net_out)")
        db.executemany("INSERT INTO metrics VALUES(NULL,?,?,?,?,?,?)", rows)
        return metrics.recent_metrics(db, NOW)


def test_timestamps_gaps_offsets_and_duplicate_samples():
    points = history([
        ("2026-12-25 23:00:00", 0, 0, 0, 0, 0),
        ("2026-12-25T22:59:59Z", 5, 6, 7, 8, 9),
        ("2026-12-26 00:00:01", 1, 2, 3, 4, 5),
        ("invalid", 1, 2, 3, 4, 5),
        ("2026-12-26T05:00:00+05:00", 1, 2, 3, 4, 5),
        ("2026-12-26T00:00:00Z", 5, 6, 7, 8, 9),
        ("2026-12-26T01:45:00+02:00", 1, 2, 3, 4, 5),
    ])
    assert [p['ts'] for p in points] == [NOW - 3600, NOW - 900, NOW]
    assert points[0]["cpu"] == points[0]["net_down_bps"] == 0
    assert points[-1] == dict(ts=NOW, cpu=5, ram=6, disk=7, net_down_bps=8, net_up_bps=9)


def test_network_without_cpu_and_bad_values_stay_separate():
    assert history([("2026-12-26T00:00:00Z", -1, 101, None, 2056.16, float("inf"))]) == [
        dict(ts=NOW, cpu=None, ram=None, disk=None, net_down_bps=2056.16, net_up_bps=None)
    ]
    assert history([]) == []
