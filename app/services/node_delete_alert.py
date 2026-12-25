"""Correlate a live 3x-ui deletion failure with its current node generation.

Only an in-memory boolean is attached to the existing fleet sample. Never put
journal messages, node IDs or client data in telemetry history or alert state.
"""
from __future__ import annotations

import json
import re
import subprocess

from services import node_performance, server_metrics


# 3x-ui v3.13 retries approximately every 35 s. Overlapping reads also cover a
# missed poll. The existing per-exit incident state coalesces repeated warnings.
_WINDOW = 75
_RECONCILE = re.compile(
    r"WARNING - node configuration reconcile: node_id=([1-9][0-9]{0,18}) "
    r"generation=([1-9][0-9]{0,18}) elapsed_ms=[0-9]{1,10}: "
    r"deliver node client deletes: client delete request received HTTP 405"
)


def _events(now):
    try:
        result = server_metrics._run(
            server_metrics.JOURNAL, "--system", "--no-pager",
            *(f"--unit={unit}" for unit in server_metrics.UNITS),
            f"--since=@{now - _WINDOW}", f"--until=@{now}",
            "--grep=^WARNING - node configuration reconcile: .* received HTTP 405$",
            "--output=json", "--output-fields=MESSAGE",
        )
        if (result is None or result.returncode or result.stderr
                or len(result.stdout) > server_metrics.JOURNAL_LIMIT
                or not result.stdout.endswith(b"\n")):
            return set()
        events = set()
        for line in result.stdout.splitlines():
            message = json.loads(line)["MESSAGE"]
            if isinstance(message, str) and (match := _RECONCILE.fullmatch(message)):
                events.add((int(match[1]), int(match[2])))
        return events
    except (OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError):
        # Without journal access the normal delayed configuration warning still works.
        return set()


def annotate(raw, rows, now):
    """Match only enabled, direct and unambiguous rows in the same API response."""
    pending = {}
    seen = set()
    duplicates = set()
    for item in raw:
        if (not isinstance(item, dict) or item.get("enable", item.get("enabled")) is not True
                or item.get("transitive", False) is not False):
            continue
        node_id, generation = item.get("id"), item.get("configDirtyAt")
        code = node_performance._key(item)
        if code in pending:
            pending[code] = None
        elif code:
            pending[code] = (node_id, generation, item.get("lastHeartbeat")) if (
                item.get("configDirty") is True and type(node_id) is int and 0 < node_id < 2**63
                and type(generation) is int and 0 < generation < (now + 1) * 1000
            ) else None
        if type(node_id) is int:
            if node_id in seen:
                duplicates.add(node_id)
            seen.add(node_id)
    events = None
    for row in rows:
        binding = pending.get(row.get("key"))
        if not binding or row.get("status") != "online" or row.get("config_dirty") is not True:
            continue
        node_id, generation, heartbeat = binding
        if (node_id in duplicates or row.get("config_dirty_at") != generation // 1000
                or type(heartbeat) is not int or row.get("ts") != heartbeat or not 0 <= now - heartbeat <= _WINDOW):
            continue
        if events is None:
            events = _events(now)
        if (node_id, generation) in events:
            row["delete_405"] = True
