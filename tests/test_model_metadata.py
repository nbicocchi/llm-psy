"""LM Studio metadata and fail-closed artifact locking."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from psybench.lmstudio import LMStudio, metadata_identity
from psybench.runner import ensure_model


class ModelMetadataTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "models.lock.json"
        self.model = {"id": "fixture", "model": "publisher/fixture", "capabilities": ["text"]}
        self.metadata = {"id": "publisher/fixture", "type": "llm", "state": "not-loaded",
                         "quantization": "Q4", "max_context_length": 32768}
        self.client = Mock()
        self.client.models.return_value = {"publisher/fixture": {"digest": "locked"}}
        self.client.show.return_value = self.metadata

    def check(self):
        return ensure_model(self.client, self.model, self.path, offline=True)

    def test_state_changes_preserve_lock(self):
        artifact = deepcopy(self.check())
        before = self.path.read_bytes()
        self.metadata["state"] = "loaded"
        self.assertEqual(self.check(), artifact)
        self.assertEqual(self.path.read_bytes(), before)

    def test_metadata_changes_fail_closed(self):
        self.check()
        before = self.path.read_bytes()
        for key, value in (("quantization", "Q8"), ("max_context_length", 2048), ("unknown", True)):
            with self.subTest(key=key):
                self.client.show.return_value = self.metadata | {key: value}
                with self.assertRaisesRegex(RuntimeError, "metadata changed"):
                    self.check()
                self.assertEqual(self.path.read_bytes(), before)

    def test_missing_checksum_does_not_create_lock(self):
        self.client.models.return_value = {"publisher/fixture": self.metadata}
        with self.assertRaisesRegex(RuntimeError, "Missing model identity"):
            self.check()
        self.assertFalse(self.path.exists())

    def test_missing_checksum_does_not_bypass_existing_lock(self):
        self.check()
        before = self.path.read_bytes()
        self.client.models.return_value = {"publisher/fixture": self.metadata}
        with self.assertRaisesRegex(RuntimeError, "Missing model identity"):
            self.check()
        self.assertEqual(self.path.read_bytes(), before)

    def test_digest_mismatch_preserves_lock(self):
        self.check()
        before = self.path.read_bytes()
        self.client.models.return_value["publisher/fixture"]["digest"] = "changed"
        with self.assertRaisesRegex(RuntimeError, "Digest mismatch"):
            self.check()
        self.assertEqual(self.path.read_bytes(), before)

    def test_model_id_is_used_without_modification(self):
        self.check()
        self.client.show.assert_called_with("publisher/fixture")
        self.assertEqual(json.loads(self.path.read_text())["fixture"]["name"], "publisher/fixture")

    def test_normalization_does_not_mutate_raw_metadata(self):
        self.metadata["loaded_context_length"] = 8192
        self.metadata["loaded_instances"] = [{"id": "runtime"}]
        before = deepcopy(self.metadata)
        metadata_identity(self.metadata)
        self.assertEqual(self.metadata, before)

    def test_load_unload_cycle_preserves_real_inventory_lock(self):
        client = LMStudio("http://127.0.0.1:1234")
        client.request = Mock(return_value={"data": [self.metadata]})
        for initially_loaded in (False, True):
            with self.subTest(initially_loaded=initially_loaded):
                path = Path(self.directory.name) / f"cycle-{initially_loaded}.json"
                self.metadata["state"] = "loaded" if initially_loaded else "not-loaded"
                if initially_loaded:
                    self.metadata["loaded_context_length"] = 8192
                else:
                    self.metadata.pop("loaded_context_length", None)
                artifact = deepcopy(ensure_model(client, self.model, path, offline=True))
                before = path.read_bytes()
                for context in (4096, None, 8192, None):
                    self.metadata["state"] = "not-loaded" if context is None else "loaded"
                    if context is None:
                        self.metadata.pop("loaded_context_length", None)
                    else:
                        self.metadata["loaded_context_length"] = context
                    self.assertEqual(
                        ensure_model(client, self.model, path, offline=True), artifact)
                    self.assertEqual(path.read_bytes(), before)

    def test_artifact_changes_still_rejected_with_real_inventory(self):
        client = LMStudio("http://127.0.0.1:1234")
        client.request = Mock(return_value={"data": [self.metadata]})
        ensure_model(client, self.model, self.path, offline=True)
        before = self.path.read_bytes()
        for key, value in (("quantization", "Q8"), ("arch", "different"),
                           ("max_context_length", 2048), ("unknown", True)):
            with self.subTest(key=key):
                client.request.return_value = {"data": [self.metadata | {key: value}]}
                with self.assertRaisesRegex(RuntimeError, "Digest mismatch"):
                    ensure_model(client, self.model, self.path, offline=True)
                self.assertEqual(self.path.read_bytes(), before)

    def test_old_identity_policy_is_not_silently_migrated(self):
        client = LMStudio("http://127.0.0.1:1234")
        client.request = Mock(return_value={"data": [self.metadata]})
        artifact = ensure_model(client, self.model, self.path, offline=True)
        artifact["details"]["identity_policy"] = "lmstudio-inventory-identity-v1"
        self.path.write_text(json.dumps({self.model["id"]: artifact}))
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "metadata changed"):
            ensure_model(client, self.model, self.path, offline=True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_inventory_identity_is_explicitly_not_a_weights_checksum(self):
        client = LMStudio("http://192.168.1.157:1234")
        client.request = Mock(return_value={"data": [self.metadata]})
        first = client.models()["publisher/fixture"]
        self.assertTrue(first["digest"].startswith("lmstudio-inventory-sha256:"))
        self.assertIs(first["details"]["weights_verified"], False)
        self.assertEqual(first["details"]["identity_policy"], "lmstudio-inventory-identity-v2")
        self.metadata["state"] = "loaded"
        self.metadata["loaded_instances"] = [{"id": "runtime"}]
        self.metadata["loaded_context_length"] = 8192
        self.assertEqual(client.models()["publisher/fixture"]["digest"], first["digest"])
        self.assertEqual(client.models()["publisher/fixture"]["metadata"]["loaded_context_length"], 8192)
        self.metadata["quantization"] = "Q8"
        self.assertNotEqual(client.models()["publisher/fixture"]["digest"], first["digest"])
