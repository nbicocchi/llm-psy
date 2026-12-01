"""Configuration-to-runner integration with fake LAN servers only."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from psybench.cli import main
from psybench.core import load_config, protocol_config
from psybench.lmstudio import LMStudio
from psybench.runner import execute
from psybench.store import Store
from tests.test_pipeline import FakeLMStudio, questionnaire


class LMStudioConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.models = [
            {"id": "server-one", "model": "tiny:1", "url": "http://192.168.1.157:1234", "capabilities": ["text"]},
            {"id": "server-two", "model": "tiny:1", "url": "http://192.168.1.200:1234", "capabilities": ["text"]},
        ]
        self.experiments = [{"id": "test", "definition": questionnaire(),
                             "repetitions": 1, "temperature": 0.7, "seed": 42, "max_tokens": 32}]

    def run_cli(self, extra=()):
        clients = {}

        def create_client(url, timeout):
            self.assertEqual(timeout, 12)
            clients[url] = FakeLMStudio()
            return clients[url]

        with patch("psybench.cli.load_config", return_value=(self.models, self.experiments, {"timeout": 12})), \
                patch("psybench.cli.LMStudio", side_effect=create_client), \
                patch("psybench.cli.export_results"), \
                patch("psybench.runner.hardware_snapshot", return_value={"fixture": True}), \
                redirect_stdout(io.StringIO()):
            code = main(["--root", str(self.root), "run", "--no-build",
                         "--log-file", str(self.root / "logs/run.log"), *extra])
        self.assertEqual(code, 0)
        return clients

    def test_cli_routes_each_model_to_its_own_server(self):
        clients = self.run_cli()
        self.assertEqual(set(clients), {model["url"] for model in self.models})
        self.assertTrue(all(len(client.calls) == 2 for client in clients.values()))
        store = Store(self.root / "data/results.sqlite3")
        try:
            manifests = store.runs().values()
            self.assertEqual({m["model_id"]: m["backend"]["url"] for m in manifests},
                             {m["id"]: m["url"] for m in self.models})
        finally:
            store.close()

    def test_model_selection_does_not_contact_other_server(self):
        clients = self.run_cli(["--model", "server-two"])
        self.assertEqual(set(clients), {"http://192.168.1.200:1234"})

    def test_failed_instance_does_not_block_next_model(self):
        healthy = FakeLMStudio()
        with patch("psybench.cli.load_config", return_value=(self.models, self.experiments, {})), \
                patch("psybench.cli.LMStudio", side_effect=[RuntimeError("server unavailable"), healthy]), \
                patch("psybench.cli.export_results"), \
                patch("psybench.runner.hardware_snapshot", return_value={"fixture": True}), \
                redirect_stdout(io.StringIO()):
            code = main(["--root", str(self.root), "run", "--no-build",
                         "--log-file", str(self.root / "logs/run.log")])
        self.assertEqual(code, 1)
        self.assertEqual(len(healthy.calls), 2)

    def test_changing_endpoint_never_resumes_another_server_run(self):
        store = Store(self.root / "data/results.sqlite3")
        self.addCleanup(store.close)
        model = deepcopy(self.models[0])
        client = FakeLMStudio()
        with redirect_stdout(io.StringIO()):
            for url in (self.models[0]["url"], self.models[1]["url"], self.models[1]["url"]):
                model["url"] = url
                self.assertEqual(execute(self.root, store, client, [model], self.experiments,
                                         {}, hardware={"fixture": True}), [])
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(len(store.runs()), 2)

    def test_validate_rejects_missing_or_public_model_endpoint(self):
        config = self.root / "config"
        config.mkdir()
        (config / "experiments.toml").write_text("experiments=[]\n")
        for endpoint in ("", 'url="http://8.8.8.8:1234"\n'):
            with self.subTest(endpoint=endpoint):
                (config / "models.toml").write_text(
                    '[[models]]\nid="test"\nmodel="test"\ncapabilities=["text"]\n' + endpoint)
                with self.assertRaises(ValueError):
                    load_config(self.root)

    def test_protocol_does_not_claim_to_set_server_context(self):
        self.assertNotIn("num_ctx", protocol_config(self.experiments[0], {}))

    def test_adapter_inventory_is_read_only(self):
        client = LMStudio(self.models[0]["url"])
        with patch.object(client, "request", return_value={"data": []}) as request:
            self.assertEqual(client.models(), {})
            request.assert_called_once_with("/api/v0/models")
