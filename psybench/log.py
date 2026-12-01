"""Timestamped, flushed, single-line events suitable for terminal and log files."""

from datetime import datetime, timezone
from contextlib import contextmanager
import json
import logging
from pathlib import Path


DEFAULT_LOG_FILE = Path("/tmp/opencode/psybench.log")
LOGGER = logging.getLogger("psybench.events")
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False
LOGGER.addHandler(logging.NullHandler())


@contextmanager
def file_logging(path):
    """Append the same flushed events to a UTF-8 file for this command only."""
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    LOGGER.addHandler(handler)
    try:
        yield path
    finally:
        LOGGER.removeHandler(handler)
        handler.close()


def event(name, *, level="INFO", **fields):
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    details = " ".join(f"{key}={json.dumps(value, ensure_ascii=True)}" for key, value in fields.items())
    line = f"{timestamp} {level:<7} {name}" + (f" {details}" if details else "")
    print(line, flush=True)
    LOGGER.log(getattr(logging, level), line)
