"""Read the last hourly report. No network or test is started by the UI."""
from __future__ import annotations

import json
import math
from pathlib import Path
import stat
import time

LABELS = {"by": "Беларусь", "lv": "Латвия", "de": "Германия"}
DIRECT = ("to_exit_mbps", "to_moscow_mbps")
REPORT = Path("/run/fargovpn-cascades/speed.json")
CONFIG = Path("/etc/fargovpn-cascades/ssh_config")


def latest():
    invalid = dict(state="unavailable", measured_at=None, nodes=[])
    try:
        try:
            st = REPORT.lstat()
        except FileNotFoundError:
            return invalid if CONFIG.is_file() else dict(invalid, state="off")
        if st.st_uid or not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_size > 8192:
            return invalid
        data = json.loads(REPORT.read_bytes())
        stamp = data["measured_at"]
        if type(stamp) is not int or stamp <= 0 or stamp > int(time.time()) + 15:
            return invalid
        if int(time.time()) - stamp > 3600:
            return dict(invalid, state="stale", measured_at=stamp)
        nodes = []
        valid = 0
        for key, label in LABELS.items():
            row = data["nodes"].get(key, {})
            clean = dict(key=key, label=label)
            for direction in DIRECT:
                value = row.get(direction)
                clean[direction] = None
                if type(value) in (float, int) and math.isfinite(value) and 0 < value <= 1_000_000:
                    clean[direction] = round(value, 3)
                    valid += 1
            nodes.append(clean)
        return dict(state="ok" if valid == 6 else "partial" if valid else "unavailable",
                    measured_at=stamp, nodes=nodes)
    except (KeyError, OSError, TypeError, ValueError, RecursionError, AttributeError, OverflowError):
        return invalid
