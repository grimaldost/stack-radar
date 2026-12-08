"""Pin the day `snapshot.main()` names its file after.

`snapshot.main()` reads the date when it runs, and a test that computes the date for itself
reads it at another moment: at import, or after `main()` returns. When the suite crosses
midnight between the two, the file is not where the test looks. A test pins the clock here
and reads the file by the date this returns, so the two cannot differ.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from stack_radar import snapshot

# Not today, so a reader that asks the real clock for its date misses the file.
PINNED_DAY = datetime.date(2026, 1, 2)


class _PinnedDate(datetime.date):
    @classmethod
    def today(cls) -> _PinnedDate:
        return cls(PINNED_DAY.year, PINNED_DAY.month, PINNED_DAY.day)


def pin_snapshot_day(monkeypatch: pytest.MonkeyPatch) -> str:
    """Make `snapshot.main()` run on a fixed day; return that day as it names the file."""
    monkeypatch.setattr(snapshot, "datetime", SimpleNamespace(date=_PinnedDate))
    return PINNED_DAY.isoformat()
