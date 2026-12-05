"""The last log lines in memory, for the Log card on the dashboard.

The app logs to stdout (docker logs); this keeps a copy of the newest
lines so they can be read in the browser. Lost on restart."""
from __future__ import annotations

import logging
from collections import deque

from app import events_store

MAX_LINES = 1000


class LogBuffer(logging.Handler):
    def __init__(self, maxlen: int = MAX_LINES) -> None:
        super().__init__(level=logging.INFO)
        self.lines: deque[tuple[int, str]] = deque(maxlen=maxlen)   # (levelno, formatted line)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
            self.lines.append((record.levelno, text))
            if record.levelno >= logging.WARNING:      # also kept in events.db
                events_store.add_log(record.created, record.levelno, text)
        except Exception:
            self.handleError(record)

    def tail(self, min_level: int = logging.INFO, limit: int = MAX_LINES) -> list[tuple[int, str]]:
        """Newest last."""
        out = [x for x in list(self.lines) if x[0] >= min_level]
        return out[-limit:]


buffer = LogBuffer()
buffer.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

