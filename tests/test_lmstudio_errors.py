"""Transport deadlines and diagnostics: no real server or inference."""

import io
import time
import unittest
import urllib.error
from unittest.mock import patch

from psybench.lmstudio import LMStudio, LMStudioError


class LMStudioErrorTests(unittest.TestCase):
    def setUp(self):
        self.client = LMStudio("http://127.0.0.1:1234", timeout=0.05)
        self.options = {"seed": 1, "temperature": 0.7, "max_tokens": 128}

    def test_total_deadline_interrupts_stalled_exchange(self):
        with patch.object(self.client.opener, "open", side_effect=lambda *a, **k: time.sleep(5)):
            started = time.monotonic()
            with self.assertRaises(LMStudioError) as raised:
                self.client.generate("test", "prompt", [], self.options)
            self.assertLess(time.monotonic() - started, 2)
            self.assertIn("exceeded", str(raised.exception))
            self.assertEqual(raised.exception.record["request"]["model"], "test")

    def test_http_error_body_and_request_are_preserved(self):
        error = urllib.error.HTTPError("http://localhost", 400, "Bad Request", {},
                                       io.BytesIO(b'{"error":"unsupported schema"}'))
        with patch.object(self.client.opener, "open", side_effect=error):
            with self.assertRaises(LMStudioError) as raised:
                self.client.generate("test", "prompt", [], self.options)
        self.assertEqual(raised.exception.record["http_status"], 400)
        self.assertEqual(raised.exception.record["raw_error_body"], '{"error":"unsupported schema"}')
        self.assertEqual(raised.exception.record["request"]["max_tokens"], 128)

    def test_malformed_completion_is_preserved(self):
        for raw in ({}, {"choices": []}, {"choices": [{"message": None}]}):
            with self.subTest(raw=raw), patch.object(self.client, "request", return_value=raw):
                result = self.client.generate("test", "prompt", [], self.options)
                self.assertEqual(result["raw"], raw)
                self.assertFalse(result["done"])
                self.assertIn("error", result)

    def test_reasoning_only_completion_is_preserved(self):
        raw = {"choices": [{"message": {"content": None, "reasoning_content": "thinking"},
                            "finish_reason": "length"}]}
        with patch.object(self.client, "request", return_value=raw):
            result = self.client.generate("test", "prompt", [], self.options)
        self.assertEqual(result["raw"], raw)
        self.assertEqual(result["finish_reason"], "length")
