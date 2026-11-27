"""Job-monitor tick planning: 3–4 ticks a day inside the user's active hours, random jitter,
never closer than 3 hours (see .agents/skills/job-monitor/SKILL.md, «Расписание»)."""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

DEFAULTS = {"enabled": False, "start_hour": 10, "end_hour": 20, "timezone": "UTC", "ticks_per_day": 3}
MIN_GAP = timedelta(hours=3)
JITTER = timedelta(minutes=20)


def normalize(monitor: dict[str, Any]) -> dict[str, Any]:
    out = {**DEFAULTS, **{k: v for k, v in monitor.items() if v is not None}}
    out["ticks_per_day"] = max(1, min(4, int(out["ticks_per_day"])))
    out["start_hour"] = max(0, min(23, int(out["start_hour"])))
    out["end_hour"] = max(1, min(24, int(out["end_hour"])))
    return out


def slots(monitor: dict[str, Any], day: datetime) -> list[datetime]:
    """Evenly spaced nominal tick times for one local day."""
    m = normalize(monitor)
    tz = ZoneInfo(m["timezone"])
    start = datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(hours=m["start_hour"])
    span = timedelta(hours=m["end_hour"] - m["start_hour"])
    n = m["ticks_per_day"]
    step = span / n
    return [start + step * i + step / 2 for i in range(n)]


def next_tick(monitor: dict[str, Any], now: datetime | None = None, last: datetime | None = None,
              rng: random.Random | None = None) -> datetime:
    m = normalize(monitor)
    tz = ZoneInfo(m["timezone"])
    rng = rng or random.Random()
    now = (now or datetime.now(tz)).astimezone(tz)
    earliest = max(now, last + MIN_GAP) if last else now
    day = now
    for _ in range(3):
        start = datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(hours=m["start_hour"])
        end = datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(hours=m["end_hour"])
        for slot in slots(m, day):
            jittered = slot + timedelta(seconds=rng.uniform(-JITTER.total_seconds(), JITTER.total_seconds()))
            jittered = min(max(jittered, start), end)
            if jittered > earliest:
                return jittered
        day = day + timedelta(days=1)
    raise RuntimeError("no slot found")  # unreachable with sane hours


def describe(monitor: dict[str, Any]) -> str:
    m = normalize(monitor)
    if not m["enabled"]:
        return "Мониторинг выключен."
    nxt = m.get("next_tick")
    when = ""
    if nxt:
        when = " Следующий тик: " + datetime.fromisoformat(nxt).astimezone(ZoneInfo(m["timezone"])).strftime("%d.%m %H:%M")
    return (
        f"Мониторинг включён: {m['ticks_per_day']} тика в день, {m['start_hour']:02d}:00–{m['end_hour']:02d}:00 "
        f"({m['timezone']}).{when}"
    )
