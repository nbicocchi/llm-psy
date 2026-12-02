"""Progress must be visible before a potentially slow request completes."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from psybench.lmstudio import LMStudio
from psybench.log import event, file_logging
from psybench.cli import main
from psybench.runner import execute
from psybench.store import Store
from tests.test_pipeline import FakeLMStudio, questionnaire


class EventLoggingTests(unittest.TestCase):
    def test_file_is_live_appended_and_handlers_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested/run.log"
            output = io.StringIO()
            with redirect_stdout(output):
                with file_logging(path):
                    event("first.event")
                    self.assertIn("first.event", path.read_text())
                with file_logging(path):
                    event("second.event")
                event("outside.event")
            text = path.read_text()
            self.assertEqual(text.count("first.event"), 1)
            self.assertEqual(text.count("second.event"), 1)
            self.assertNotIn("outside.event", text)
            self.assertEqual(
                [line.split(" ", 1)[1] for line in text.splitlines()],
                [line.split(" ", 1)[1] for line in output.getvalue().splitlines()[:2]],
            )

    def test_cli_custom_log_file_contains_start_and_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "logs/run.log"
            with redirect_stdout(io.StringIO()), \
                    patch("psybench.cli.load_config", return_value=([], [], {})), \
                    patch("psybench.cli.export_results"):
                self.assertEqual(main(["--root", str(root), "run", "--no-build",
                                       "--log-file", str(path)]), 0)
            text = path.read_text()
            self.assertIn("command.started", text)
            self.assertIn("run.selection", text)
            self.assertIn("export.completed", text)
            self.assertIn("command.completed", text)

    def test_cli_default_log_file_can_be_followed_without_shell_redirect(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "default.log"
            with redirect_stdout(io.StringIO()), \
                    patch("psybench.cli.DEFAULT_LOG_FILE", path), \
                    patch("psybench.cli.load_config", return_value=([], [], {})), \
                    patch("psybench.cli.export_results"):
                self.assertEqual(main(["--root", str(root), "run", "--no-build"]), 0)
            self.assertIn("command.completed", path.read_text())

    def test_bad_log_path_fails_before_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            with redirect_stdout(io.StringIO()), patch("psybench.cli.LMStudio") as client:
                self.assertEqual(main(["run", "--log-file", directory]), 1)
                client.assert_not_called()

    def test_timestamp_fields_escaping_and_immediate_flush(self):
        with patch("builtins.print") as output:
            event("test.event", text="one\n\x1b[31mtwo", count=2)
        line = output.call_args.args[0]
        self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d INFO +test.event ")
        self.assertNotIn("\n", line)
        self.assertNotIn("\x1b", line)
        self.assertIn('text="one\\n\\u001b[31mtwo"', line)
        self.assertTrue(output.call_args.kwargs["flush"])

    def test_terminal_uses_local_time_and_file_keeps_utc(self):
        instant = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
        local = instant.astimezone(timezone(timedelta(hours=1)))
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.log"
            with patch("psybench.log.datetime") as clock, \
                    file_logging(path), redirect_stdout(output):
                clock.now.return_value.isoformat.return_value = instant.isoformat(timespec="milliseconds")
                clock.now.return_value.astimezone.return_value = local
                event("test.event")
                event("question.saved", model="local", experiment="test",
                      trial=1, total=2, status="ok")
            self.assertTrue(all(line.startswith("2026-12-02T17:00:00.000+01:00")
                                for line in output.getvalue().splitlines()))
            self.assertTrue(all(line.startswith("2026-12-02T16:00:00.000Z")
                                for line in path.read_text().splitlines()))

    def test_http_request_is_logged_before_network_wait(self):
        client = LMStudio("http://127.0.0.1:1234")
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.log"

            def network(endpoint, payload):
                text = path.read_text()
                self.assertIn("http.request.started", text)
                self.assertIn('timeout_seconds=120', text)
                self.assertNotIn("http.response.received", text)
                return {"data": []}

            with file_logging(path), redirect_stdout(output), \
                    patch.object(client, "_request", side_effect=network):
                client.request("/api/v0/models")
            text = path.read_text()
        self.assertEqual(output.getvalue(), "")
        self.assertIn('url="http://127.0.0.1:1234/api/v0/models"', text)
        self.assertIn("http.response.received", text)
        self.assertIn("elapsed_seconds=", text)

    def test_http_error_is_timed_and_logged(self):
        output = io.StringIO()
        client = LMStudio("http://127.0.0.1:1234")
        with redirect_stdout(output), patch.object(client, "_request", side_effect=TimeoutError("timeout")):
            with self.assertRaises(TimeoutError):
                client.request("/api/v0/models")
        self.assertIn("ERROR", output.getvalue())
        self.assertIn("http.request.failed", output.getvalue())
        self.assertIn('error="timeout"', output.getvalue())

    def test_question_logging_includes_context_response_error_and_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(root / "data/results.sqlite3")
            self.addCleanup(store.close)
            client = FakeLMStudio()
            output = io.StringIO()
            model = {"id": "test", "model": "tiny:1", "url": "http://127.0.0.1:1234",
                     "capabilities": ["text"]}
            experiment = {"id": "test", "definition": questionnaire(), "repetitions": 1,
                          "temperature": 0.7, "seed": 42, "max_tokens": 32}
            path = root / "run.log"

            def generate(*args, **kwargs):
                self.assertIn("question.request.started", path.read_text())
                if 'item="b"' in path.read_text():
                    self.assertNotIn("Request 2/2", output.getvalue())
                    raise TimeoutError("deadline reached")
                self.assertNotIn(" | Request ", output.getvalue())
                return {"done": True, "response": '{"choice": 4}', "finish_reason": "stop",
                        "raw": {"usage": {"completion_tokens": 6}}}

            with file_logging(path), redirect_stdout(output), \
                    patch.object(client, "generate", side_effect=generate):
                execute(root, store, client, [model], [experiment], {}, hardware={"test": True})
            console = output.getvalue()
            self.assertIn("test | Test 1/1 | Request 1/2 | Repetition 1/1 | OK", console)
            self.assertIn("test | Test 1/1 | Request 2/2 | Repetition 1/1 | ERROR", console)
            self.assertEqual(len([line for line in console.splitlines() if " | Request " in line]), 2)
            self.assertNotIn('choice', console)
            self.assertNotIn("question.response.received", console)
            text = path.read_text()
            for name in ("runner.started", "model.started", "experiment.started",
                         "question.request.started", "question.response.received",
                         "question.failed", "question.saved", "experiment.completed",
                         "runner.completed"):
                self.assertIn(name, text)
            self.assertIn('trial=1 total=2', text)
            self.assertIn('finish_reason="stop"', text)
            self.assertIn('text="{\\"choice\\": 4}"', text)
            self.assertIn('next_action="next question"', text)
            self.assertIn('"ok": 1', text)
            self.assertIn('"error": 1', text)
            self.assertTrue(all(re.match(r"^\d{4}-\d\d-\d\dT", line) for line in text.splitlines()))

    def test_terminal_statuses_do_not_expose_responses(self):
        output = io.StringIO()
        with redirect_stdout(output):
            event("question.request.started", model="local-model", experiment="test",
                  experiment_index=2, experiment_total=15, trial=3, total=100)
            for status in ("ok", "refusal", "invalid", "error"):
                event("question.saved", model="local-model", experiment="test",
                      experiment_index=2, experiment_total=15,
                      trial=3, total=100, repetition=2, repetitions=2,
                      status=status, text="private response")
            event("question.response.received", text="private response")
            event("question.skipped", model="local-model", trial=1, total=100)
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 4)
        for line, status in zip(lines, ("OK", "REFUSAL", "INVALID RESPONSE", "ERROR")):
            self.assertIn(f"local-model | Test 2/15 | Request 3/100 | Repetition 2/2 | {status}", line)
            self.assertNotIn(" | test | ", line)
        self.assertNotIn("private response", output.getvalue())

    def test_repetitions_share_the_request_status_line_and_remain_in_file(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.log"
            with file_logging(path), redirect_stdout(output):
                for repetition in (1, 2):
                    event("question.saved", model="fixture", experiment_index=1,
                          experiment_total=1, trial=repetition, total=2,
                          repetition=repetition, repetitions=2, status="ok")
            lines = output.getvalue().splitlines()
            self.assertEqual(len(lines), 2)
            for repetition, line in enumerate(lines, 1):
                self.assertIn(f"Repetition {repetition}/2 | OK", line)
            details = path.read_text()
            self.assertIn("repetition=1 repetitions=2", details)
            self.assertIn("repetition=2 repetitions=2", details)
