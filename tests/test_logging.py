"""Progress must be visible before a potentially slow request completes."""

from contextlib import redirect_stdout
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
            self.assertEqual(text.splitlines(), output.getvalue().splitlines()[:2])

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
        self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z INFO +test.event ")
        self.assertNotIn("\n", line)
        self.assertNotIn("\x1b", line)
        self.assertIn('text="one\\n\\u001b[31mtwo"', line)
        self.assertTrue(output.call_args.kwargs["flush"])

    def test_http_request_is_logged_before_network_wait(self):
        client = LMStudio("http://127.0.0.1:1234")
        output = io.StringIO()

        def network(path, payload):
            self.assertIn("http.request.started", output.getvalue())
            self.assertIn('timeout_seconds=120', output.getvalue())
            self.assertNotIn("http.response.received", output.getvalue())
            return {"data": []}

        with redirect_stdout(output), patch.object(client, "_request", side_effect=network):
            client.request("/api/v0/models")
        text = output.getvalue()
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

            def generate(*args, **kwargs):
                self.assertIn("question.request.started", output.getvalue())
                self.assertIn('message="Waiting for LM Studio response"', output.getvalue())
                if 'item="b"' in output.getvalue():
                    raise TimeoutError("deadline reached")
                return {"done": True, "response": '{"choice": 4}', "finish_reason": "stop",
                        "raw": {"usage": {"completion_tokens": 6}}}

            with redirect_stdout(output), patch.object(client, "generate", side_effect=generate):
                execute(root, store, client, [model], [experiment], {}, hardware={"test": True})
            text = output.getvalue()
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
