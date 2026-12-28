"""UTC weekly entry schedule with carry-over and shared symbol slots."""
from bisect import bisect_left
from datetime import datetime
import json


def ns(text):
    return int(datetime.fromisoformat(text).timestamp()) * 10**9


class WeeklyUniverse:
    def __init__(self, path):
        doc = json.loads(path.read_text())
        weeks = doc["weeks"]
        self.starts = [ns(week["start"]) for week in weeks]
        self.selections = [frozenset(week["symbols"]) for week in weeks]
        self.symbols = sorted(set().union(*self.selections))
        self.slots = int(doc["max_symbols"])
        if (not self.symbols and not doc.get("allow_empty_weeks", False)) or not self.starts or self.starts != sorted(set(self.starts)) or self.slots <= 0:
            raise ValueError("Invalid weekly universe schedule")
        if any((not selected and not doc.get("allow_empty_weeks", False)) or len(selected)>self.slots for selected in self.selections):
            raise ValueError("Invalid weekly selection size")
        if any(not symbol.endswith("USDT") for symbol in self.symbols):
            raise ValueError("Weekly replay requires USDT instruments")
        self.strategies = {}

    def selected(self, symbol, bar_ns):
        # A decision created at the weekly close applies to the following hour.
        index = bisect_left(self.starts, bar_ns)-1
        return index >= 0 and symbol in self.selections[index]

    def has_slot(self, strategy):
        def occupied(candidate):
            return any(p.legs for p in candidate.sides.values()) or any(
                item.kind in {"entry", "add"} for item in candidate.pending.values())
        return occupied(strategy) or sum(occupied(s) for s in self.strategies.values()) < self.slots
