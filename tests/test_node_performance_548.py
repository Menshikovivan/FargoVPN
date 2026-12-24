"""Synthetic nodes/list samples. No panel, DNS or system queries."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from services import node_performance as p


T = 21000 * p.DAY + 1200


def nodes(t):
    return [dict(name=name, address="private-fixture.example", remark="private-fixture",
                 apiToken="never-store", guid="no-identity", lastError="private-failure",
                 enable=True, status="online", lastHeartbeat=t, cpuPct=12, memPct=40,
                 netUp=150_000, netDown=10, latencyMs=34, xrayState="running", xrayError="",
                 configDirty=False, configDirtyAt=0)
            for name in ("🇧🇾 Беларусь", "Riga LV1", "de-frankfurt-1")]


def speed(t):
    return dict(measured_at=t, state="ok",
                nodes=[dict(key=key, to_exit_mbps=value, to_moscow_mbps=value + 10)
                       for key, value in zip(p.KEYS, (50, 180, 90))])


class ExitLoad(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        target = patch.object(p, "STORE", base / "exit-load")
        target.start()
        self.addCleanup(target.stop)

    def series(self, count=3, start=T, mutate=None):
        for i in range(count):
            stamp = start + i * p.STEP
            rows = nodes(stamp)
            if mutate:
                mutate(i, rows)
            self.assertTrue(p.record_nodes(rows, now=stamp))
        return stamp

    def test_read_only_empty_and_partial(self):
        result = p.report(speed(T), now=T)
        self.assertIsNone(result["recommendation"])
        self.assertFalse(p.STORE.exists())
        self.assertEqual([r["status"] for r in result["nodes"]], ["unknown"] * 3)
        rows = nodes(T)
        rows[0].update(netUp=0, cpuPct=0, memPct=0, unavailableMetrics=["netDown", "cpuPct"])
        rows[1].update(configDirty=True, configDirtyAt=(T - 76) * 1000 + 300, xrayError="private-fixture")
        rows[2].update(netUp=True, cpuPct="0", memPct=102, latencyMs=-2)
        p.record_nodes(rows, now=T)
        by, lv, de = p.current(now=T)
        self.assertEqual((by["net_up"], by["mem_pct"]), (0, 0))
        self.assertIsNone(by["net_down"])
        self.assertIsNone(by["cpu_pct"])
        self.assertTrue(lv["xray_error"])
        self.assertEqual(lv["config_dirty_at"], T - 76)
        self.assertTrue(all(de[k] is None for k in ("net_up", "cpu_pct", "mem_pct", "latency_ms")))

    def test_duplicate_identity_and_transitive_do_not_count(self):
        rows = nodes(T)
        rows += [rows[0].copy(), dict(rows[1], transitive=True, parentGuid="fixture")]
        rows[2]["enable"] = False
        p.record_nodes(rows, now=T)
        self.assertEqual([r["status"] for r in p.current(now=T)], ["unknown", "online", "unknown"])
        rows = [dict(nodes(T)[0], name="DE / BY")]
        p.record_nodes(rows, now=T + 1)
        self.assertTrue(all(r["status"] == "unknown" for r in p.current(now=T + 1)))

    def test_direct_nodes_with_master_parent_guid_are_not_transitive(self):
        def direct_with_descendant(i, rows):
            for idx, row in enumerate(rows, 1):
                row.update(id=idx, parentGuid="synthetic-master")
            rows[1]["transitive"] = False
            rows.append(dict(rows[1], id=0, parentGuid="synthetic-child", transitive=True, cpuPct=98))
        t = self.series(mutate=direct_with_descendant)
        readings = p.current(now=t)
        self.assertEqual([(r["status"], r["cpu_pct"]) for r in readings], [("online", 12)] * 3)
        self.assertEqual(p.report(speed(t), now=t)["recommendation"]["key"], "lv")
        for path in p.STORE.iterdir():
            self.assertNotIn("synthetic-", path.read_text())

    def test_no_personal_or_error_fields_persist(self):
        t = self.series(4, mutate=lambda i, rows: rows[0].update(xrayError="private-fixture"))
        output = p.report(speed(t), now=t)
        self.assertNotIn("config_dirty", output["nodes"][0])
        self.assertFalse(output["nodes"][0]["eligible"])
        contents = json.dumps(output) + "".join(path.read_text() for path in p.STORE.iterdir())
        for marker in ("private-fixture", "never-store", "no-identity", "private-failure",
                       "xrayError", "apiToken", "address", "guid", "remark", "frankfurt"):
            self.assertNotIn(marker, contents)

    def test_deduplication_across_boundary_stale_and_out_of_order(self):
        t = T - 5
        p.record_nodes(nodes(t), now=t)
        with patch.object(p, "_publish") as write:
            self.assertTrue(p.record_nodes(nodes(t), now=T + 5))
            write.assert_not_called()
        self.assertFalse(p.record_nodes(nodes(t - 1), now=t - 1))
        self.assertEqual(p.current(now=t)[0]["ts"], t)
        stale = p.report(speed(T), now=t + p.FRESH + 1)
        self.assertIsNone(stale["recommendation"])
        self.assertTrue(all(row["status"] == "stale" and row["cpu_pct"] is None
                            and row["net_up"] is None for row in stale["nodes"]))
        p.record_nodes(nodes(T + 600), now=T + 5)
        self.assertIsNone(p.current(now=T + 5)[0]["ts"])

    def test_recommendation_requires_recent_two_way_speed_and_distinct_health(self):
        self.series(2)
        self.assertIsNone(p.report(speed(T), now=T + p.STEP)["recommendation"])
        t = T + 2 * p.STEP
        p.record_nodes(nodes(t), now=t)
        valid = p.report(speed(t), now=t)
        self.assertEqual(valid["recommendation"]["key"], "lv")
        self.assertEqual(valid["nodes"][1]["stability_pct"], 100)
        self.assertEqual(valid["nodes"][1]["samples"], 3)
        self.assertIn("между Москвой и выходом", valid["note"])
        bot = p.report(speed(t), now=t, history=False)
        self.assertEqual(bot["recommendation"], valid["recommendation"])
        self.assertTrue(all(not node["history"] for node in bot["nodes"]))
        for snapshot in (speed(t - 3601), speed(t + 1), dict(speed(t), state="stale")):
            stale = p.report(snapshot, now=t)
            self.assertIsNone(stale["recommendation"])
            self.assertIsNone(stale["nodes"][1]["to_exit_mbps"])
        partial = speed(t)
        partial["nodes"][1]["to_moscow_mbps"] = None
        rows = p.report(partial, now=t)
        self.assertEqual(rows["recommendation"]["key"], "de")
        self.assertFalse(rows["nodes"][1]["eligible"])

    def test_missing_failed_or_overloaded_node_never_wins(self):
        def mutate(i, rows):
            if i == 1:
                rows[1]["status"] = "offline"
            if i == 2:
                rows[0]["memPct"] = 92
                rows[2]["configDirty"] = True
        t = self.series(mutate=mutate)
        result = p.report(speed(t), now=t)
        self.assertEqual(result["nodes"][1]["stability_pct"], 66.7)
        self.assertIsNone(result["recommendation"])
        self.assertTrue(all(not n["eligible"] for n in result["nodes"]))
        p.record_nodes([], now=t + 30)
        self.assertTrue(all(n["status"] == "unknown" for n in p.current(now=t + 30)))
        p.record_nodes(nodes(t + 2 * p.STEP), now=t + 2 * p.STEP)
        new = p.report(speed(t), now=t + 2 * p.STEP)
        self.assertIsNone(new["recommendation"])
        self.assertIsNone(new["nodes"][1]["history"][-2]["cpu_pct"])
        self.assertEqual(new["nodes"][1]["samples"], 1)

    def test_slow_direction_and_load_influence_comparison(self):
        t = self.series()
        data = speed(t)
        data["nodes"][1]["to_moscow_mbps"] = 41
        self.assertEqual(p.report(data, now=t)["recommendation"]["key"], "de")
        active = nodes(t + 30)
        active[1]["cpuPct"] = 82
        p.record_nodes(active, now=t + 30)
        self.assertEqual(p.report(speed(t), now=t + 30)["recommendation"]["key"], "de")
        data["nodes"][2]["to_exit_mbps"] = 50
        self.assertIsNone(p.report(data, now=t + 30)["recommendation"])

    def test_utc_boundary_average_and_retention(self):
        start = 21000 * p.DAY - 3 * p.STEP
        t = self.series(6, start, lambda i, rows: rows[1].update(cpuPct=i * 10 if i else None))
        raw = p.report(speed(t), now=t)
        self.assertEqual(len(raw["nodes"][1]["history"]), 6)
        for hours, step in ((168, 1800), (720, 7200)):
            result = p.report(speed(t), now=t, hours=hours)
            self.assertEqual(result["interval_seconds"], step)
            self.assertEqual(result["recommendation"], raw["recommendation"])
            history = result["nodes"][1]["history"]
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["cpu_pct"], 30)
            self.assertEqual(history[0]["samples"], 6)
        later = t + (p.KEEP_DAYS + 2) * p.DAY
        p.record_nodes(nodes(later), now=later)
        self.assertFalse(list(p.STORE.glob("load-*.json")))
        self.assertEqual(len(p.report(speed(later), now=later, hours=720)["nodes"][0]["history"]), 1)

    def test_corrupt_storage_is_not_exposed(self):
        p.STORE.mkdir()
        (p.STORE / p.LATEST).write_text('{"address":"private-fixture"}')
        (p.STORE / p._day(T // p.DAY)).write_text("[] broken")
        data = p.report(speed(T), now=T)
        self.assertIsNone(data["recommendation"])
        self.assertNotIn("private-fixture", json.dumps(data))
        self.assertTrue(p.record_nodes(nodes(T), now=T))
        self.assertEqual(p.current(now=T)[1]["status"], "online")

    def test_channel_capacity_freshness_and_unavailable_metrics(self):
        t = self.series()
        cfg = SimpleNamespace(SERVER_ALERT_TRAFFIC_LV_MBIT=100, SERVER_ALERT_TRAFFIC_PERCENT=60)
        for field in ("netUp", "netDown"):
            rows = nodes(t)
            rows[1][field] = 60 * 125000
            p.record_nodes(rows, now=t)
            result = p.report(speed(t), now=t, history=False, config=cfg)
            lv = result["nodes"][1]
            self.assertTrue(lv["saturated"])
            self.assertEqual(lv["utilization_pct"], 60)
            self.assertFalse(lv["eligible"])
            self.assertEqual(result["recommendation"]["key"], "de")
        for metric in ("netDown", "xray_state", "xrayError", "configDirty"):
            rows = nodes(t)
            rows[1]["unavailableMetrics"] = [metric]
            p.record_nodes(rows, now=t)
            self.assertFalse(p.report(speed(t), now=t, config=cfg)["nodes"][1]["eligible"])
        p.record_nodes(nodes(t), now=t)
        cfg.SERVER_ALERT_TRAFFIC_LV_MBIT = 0
        self.assertFalse(p.report(speed(t), now=t, config=cfg)["nodes"][1]["eligible"])
        self.assertEqual(p.FRESH, 75)
        self.assertEqual(p.report(speed(t), now=t + 75)["recommendation"]["key"], "lv")
        self.assertIsNone(p.report(speed(t), now=t + 76)["recommendation"])

    def test_same_speed_and_resources_prefer_more_free_bandwidth_below_threshold(self):
        t = self.series()
        data = speed(t)
        data["nodes"][2].update(to_exit_mbps=180, to_moscow_mbps=190)
        self.assertIsNone(p.report(data, now=t)["recommendation"])
        for index, expected in ((1, "de"), (2, "lv")):
            rows = nodes(t)
            rows[index]["netDown"] = 50 * 125000  # 20% of the default 250 Mbit/s
            p.record_nodes(rows, now=t)
            result = p.report(data, now=t)
            self.assertTrue(all(node["eligible"] for node in result["nodes"]))
            self.assertEqual(result["recommendation"]["key"], expected)


if __name__ == "__main__":
    unittest.main()
