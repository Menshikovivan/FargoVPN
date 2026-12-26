"""Bounded read of previously collected server metrics for the first paint."""
import math
from datetime import datetime, timezone

_FIELDS = ('cpu', 'ram', 'disk', 'net_down_bps', 'net_up_bps')


def _number(value, percent=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or value > (100 if percent else 2**53 - 1):
        return None
    return round(value, 2)


def recent_metrics(connection, now):
    # At most one stored point every 10 seconds. Use the existing primary key,
    # then compare parsed timestamps instead of ordering textual timezone offsets.
    rows = connection.execute(
        'SELECT created_at,cpu,ram,disk,net_in,net_out FROM metrics ORDER BY id DESC LIMIT 361'
    ).fetchall()
    points = {}
    for row in rows:
        try:
            stamp = datetime.fromisoformat(str(row[0]))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            ts = int(stamp.timestamp())
        except (ValueError, OverflowError, OSError):
            continue
        if ts in points or not now - 3600 <= ts <= now:
            continue
        points[ts] = {'ts': ts, **{field: _number(row[i + 1], i < 3)
                                  for i, field in enumerate(_FIELDS)}}
    return [points[key] for key in sorted(points)]
