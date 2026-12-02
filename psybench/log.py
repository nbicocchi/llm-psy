"""Readable terminal progress and detailed, flushed, structured file events."""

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


def console_message(name, fields):
    """Return a short progress message, None for detail-only events."""
    test_context = (
        f"{fields.get('model', '?')} | "
        f"Test {fields.get('experiment_index', '?')}/{fields.get('experiment_total', '?')}"
    )
    context = (
        f"{test_context} | "
        f"Request {fields.get('trial', '?')}/{fields.get('total', '?')} | "
        f"Repetition {fields.get('repetition', '?')}/{fields.get('repetitions', '?')}"
    )
    if name == "question.request.started":
        return None
    if name == "question.saved":
        status = {
            "ok": "OK", "refusal": "REFUSAL",
            "invalid": "INVALID RESPONSE", "error": "ERROR",
        }.get(fields.get("status"), "UNKNOWN")
        return f"{context} | {status}"
    if name == "question.skipped":
        return None
    if name == "question.interrupted":
        return f"{context} | INTERRUPTED (will retry on restart)"
    if name == "experiment.started":
        return (
            f"{test_context} | "
            f"Total: {fields['total_trials']} requests (including previously saved requests)"
        )
    if name == "experiment.completed":
        counts = fields["counts"]
        return (
            f"{test_context} | Finished: "
            f"{counts['ok']} OK, {counts['refusal']} refusals, "
            f"{counts['invalid']} invalid, {counts['error']} errors, "
            f"{counts['skipped']} previously saved"
        )
    if name in {
        "http.request.started", "http.response.received",
        "question.response.received", "question.failed",
    }:
        return None
    return False


def event(name, *, level="INFO", **fields):
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    local_timestamp = now.astimezone().isoformat(timespec="milliseconds")
    details = " ".join(f"{key}={json.dumps(value, ensure_ascii=True)}" for key, value in fields.items())
    line = f"{timestamp} {level:<7} {name}" + (f" {details}" if details else "")
    message = console_message(name, fields)
    if message is False:
        print(f"{local_timestamp} {level:<7} {name}" + (f" {details}" if details else ""), flush=True)
    elif message is not None:
        print(f"{local_timestamp} {message}", flush=True)
    LOGGER.log(getattr(logging, level), line)
