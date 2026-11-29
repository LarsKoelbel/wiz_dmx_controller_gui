"""In-memory message history fed by the logging module.

Log records with ``extra={"notify": True}`` (and every ERROR) are shown as
pop-up messages in the UI; everything else only appears in the console.
"""
import collections
import logging
import threading


class MessageLog(logging.Handler):
    def __init__(self, maxlen=2000):
        super().__init__(level=logging.DEBUG)
        self._buf = collections.deque(maxlen=maxlen)
        self._seq = 0
        self._lock2 = threading.Lock()

    def emit(self, record):
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            msg += f" ({record.exc_info[1]})"
        notify = getattr(record, "notify", record.levelno >= logging.ERROR)
        with self._lock2:
            self._seq += 1
            self._buf.append({
                "id": self._seq,
                "t": record.created,
                "level": record.levelname.lower(),
                "src": record.name,
                "msg": msg,
                "notify": bool(notify),
            })

    def since(self, last_id: int, limit=500):
        with self._lock2:
            out = [m for m in self._buf if m["id"] > last_id]
        return out[-limit:]

    @property
    def last_id(self):
        return self._seq


NOTIFY = {"notify": True}
QUIET = {"notify": False}
