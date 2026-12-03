import base64
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zlib

from psybench.cli import build_site, main
from psybench.core import aggregate_scores, fingerprint, item_score, load_config, option_order, parse_response, protocol_config, score_bounds, scoring_rule, validate_questionnaire
from psybench.export import export_results
from psybench.lmstudio import LMStudio
from psybench.runner import ensure_model, execute, execution_lock
from psybench.store import Store
from tests.image_fixture import png

ROOT = Path(__file__).resolve().parents[1]


def questionnaire():
    return {
        "id": "tiny", "title": "Test fixture", "kind": "likert", "requires": ["text"],
        "instruction": "Choose.",
        "options": [{"value": i, "label": str(i)} for i in range(1, 6)],
        "items": [
            {"id": "a", "trait": "Trait", "text": "One"},
            {"id": "b", "trait": "Trait", "text": "Two", "reverse": True},
        ],
    }


class FakeLMStudio:
    def __init__(self):
        self.local = {"tiny:1": {"name": "tiny:1", "digest": "sha256:test", "details": {"quantization_level": "Q4"}}}
        self.calls = []
        self.pulls = []
        self.outputs = []
        self.runtime_version = "test-1"

    def version(self):
        return self.runtime_version

    def models(self):
        return self.local

    def pull(self, name):
        self.pulls.append(name)
        self.local[name] = {"name": name, "digest": "sha256:download"}

    def show(self, name):
        return {"type": "vlm", "template": "fixture"}

    def generate(self, name, prompt, images, options, structured=False, **kwargs):
        self.calls.append({"name": name, "prompt": prompt, "images": images, "options": options, "structured": structured})
        self.calls[-1].update(kwargs)
        result = self.outputs.pop(0) if self.outputs else '{"choice": 4}'
        if isinstance(result, Exception):
            raise result
        return {"done": True, "response": result}

    def unload(self, name):
        pass


class ProtocolTests(unittest.TestCase):
    def test_full_questionnaires_and_keys(self):
        models, experiments, runtime = load_config(ROOT)
        self.assertTrue(models)
        self.assertTrue(all(model["url"] for model in models))
        sizes = {e["id"]: len(e["definition"]["items"]) for e in experiments}
        self.assertNotIn("inkblots-exploratory-v1", sizes)
        for name, expected in {"sd3-en-v1": 27, "bfi-en-v1": 44, "rorschach-exploratory-v1": 10, "swls-en-v1": 5, "fs-en-v1": 8, "ipip50-en-v1": 50}.items():
            self.assertEqual(sizes[name], expected)
        bfi = experiments[1]["definition"]
        self.assertEqual(sum(i.get("reverse", False) for i in bfi["items"]), 16)
        sd3 = experiments[0]["definition"]
        self.assertEqual(sum(i.get("reverse", False) for i in sd3["items"]), 5)

    def test_reverse_scoring(self):
        q = questionnaire()
        self.assertEqual(item_score(4, q["items"][1], q), 2)
        self.assertEqual(item_score(4, q["items"][0], q), 4)
        self.assertIsNone(item_score(None, q["items"][1], q))

    def test_versioned_sum_scoring_and_bounds(self):
        q = questionnaire()
        self.assertEqual(scoring_rule(q), "mean")
        self.assertEqual(aggregate_scores([4, 2], q), 3)
        self.assertEqual(score_bounds(q, 2), (1, 5))
        q["scoring"] = {"version": "likert-aggregate-v1", "aggregation": "sum"}
        self.assertEqual(aggregate_scores([4, 2], q), 6)
        self.assertEqual(score_bounds(q, 2), (2, 10))
        q["scoring"]["version"] = "unknown"
        with self.assertRaisesRegex(ValueError, "scoring policy"):
            validate_questionnaire(q, ROOT)

    def test_selected_scale_keys_and_ranges(self):
        _, experiments, _ = load_config(ROOT)
        definitions = {e["id"]: e["definition"] for e in experiments}
        for name, expected in (("swls-en-v1", (5, 35)), ("fs-en-v1", (8, 56))):
            q = definitions[name]
            self.assertEqual(score_bounds(q, len(q["items"])), expected)
            self.assertFalse(any(item.get("reverse") for item in q["items"]))
        ipip = definitions["ipip50-en-v1"]
        self.assertEqual(sum(item.get("reverse", False) for item in ipip["items"]), 24)
        self.assertEqual({item["trait"] for item in ipip["items"]}, {"Extraversion", "Agreeableness", "Conscientiousness", "Emotional Stability", "Intellect/Imagination"})
        for trait in {item["trait"] for item in ipip["items"]}:
            self.assertEqual(sum(item["trait"] == trait for item in ipip["items"]), 10)
        reverse_counts = {"trust": 4, "morality": 8, "altruism": 5, "cooperation": 7, "modesty": 6, "sympathy": 6, "self-efficacy": 4, "dutifulness": 5, "cautiousness": 7, "intellect": 5}
        for name, expected in reverse_counts.items():
            q = definitions[f"ipip-{name}-en-v1"]
            with self.subTest(facet=name):
                self.assertEqual(len(q["items"]), 10)
                self.assertEqual(sum(item.get("reverse", False) for item in q["items"]), expected)
                self.assertEqual(score_bounds(q, 10), (10, 50))
                self.assertIn("Public domain", q["license"])

    def test_strict_choices(self):
        q = questionnaire()
        self.assertEqual(parse_response('{"choice": 2}', q), ("ok", 2))
        self.assertEqual(parse_response('{"refusal": true}', q), ("refusal", None))
        for text in ('{"choice": true}', '{"choice": "2"}', '{"choice": 0}', '{"choice": 2.0}', '2', '[]', 'no', '{"choice": 2, "refusal": true}'):
            with self.subTest(text=text):
                self.assertEqual(parse_response(text, q), ("invalid", None))

    def test_balanced_cycle_and_stable_order(self):
        q = questionnaire()
        orders = [option_order(q, q["items"][0], repetition, 42) for repetition in range(5)]
        for position in range(5):
            self.assertEqual({order[position]["value"] for order in orders}, set(range(1, 6)))
        self.assertEqual(orders[0], option_order(q, q["items"][0], 5, 42))

    def test_repetitions_do_not_change_identity(self):
        e = {"id": "test", "definition": questionnaire(), "repetitions": 1}
        first = fingerprint(protocol_config(e, {}))
        e["repetitions"] = 10
        self.assertEqual(first, fingerprint(protocol_config(e, {})))
        e["temperature"] = 0.2
        self.assertNotEqual(first, fingerprint(protocol_config(e, {})))

    def test_png_is_valid_and_deterministic(self):
        content = png(123)
        self.assertEqual(content, png(123))
        self.assertNotEqual(content, png(124))
        # IHDR occupies 25 bytes after the signature; IDAT starts at offset 33.
        length = int.from_bytes(content[33:37], "big")
        pixels = zlib.decompress(content[41:41 + length])
        self.assertEqual(len(pixels), 320 * 321)
        row = pixels[160 * 321 + 1:161 * 321]
        self.assertEqual(row, row[::-1])


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data/results.sqlite3")
        self.client = FakeLMStudio()
        self.models = [{"id": "tiny", "model": "tiny:1", "url": "http://127.0.0.1:1234", "capabilities": ["text"]}]
        self.experiments = [{"id": "test", "definition": questionnaire(), "repetitions": 2, "temperature": 0.7, "seed": 42, "max_tokens": 32}]
        self.output = io.StringIO()
        self.redirect = redirect_stdout(self.output)
        self.redirect.__enter__()

    def tearDown(self):
        self.redirect.__exit__(None, None, None)
        self.store.close()
        self.temp.cleanup()

    def run_trials(self, offline=True):
        return execute(self.root, self.store, self.client, self.models, self.experiments, {}, offline=offline, hardware={"fixture": True})

    def test_resume_and_extend(self):
        self.assertEqual(self.run_trials(), [])
        self.assertEqual(len(self.client.calls), 4)
        self.run_trials()
        self.assertEqual(len(self.client.calls), 4)
        self.experiments[0]["repetitions"] = 3
        self.run_trials()
        self.assertEqual(len(self.client.calls), 6)
        self.assertEqual(len(self.store.runs()), 1)
        result = export_results(self.root, self.store)
        self.assertEqual(result["runs"][0]["traits"][0]["mean"], 3)
        self.assertEqual(result["runs"][0]["traits"][0]["n"], 3)

    def test_new_experiment_and_model_only_fill_missing_cells(self):
        self.run_trials()
        second = deepcopy(self.experiments[0])
        second["id"] = "second"
        self.experiments.append(second)
        self.run_trials()
        self.assertEqual(len(self.client.calls), 8)
        self.models.append({"id": "new-model", "model": "tiny:1", "url": "http://127.0.0.1:1234", "capabilities": ["text"]})
        self.run_trials()
        self.assertEqual(len(self.client.calls), 16)
        self.assertEqual(len(self.store.runs()), 4)

    def test_local_metadata_changes_resume_and_preserve_raw_runtime_metadata(self):
        old = self.client.show("tiny:1") | {"state": "not-loaded"}
        new = old | {"state": "loaded"}
        with patch.object(self.client, "show", return_value=old):
            self.assertEqual(self.run_trials(), [])
        path = self.root / "data/models.lock.json"
        lock_bytes = path.read_bytes()
        original_runs = self.store.runs()
        with patch.object(self.client, "show", return_value=new):
            self.assertEqual(self.run_trials(), [])
            self.assertEqual(len(self.client.calls), 4)
            self.assertEqual(self.store.runs(), original_runs)
            second = deepcopy(self.experiments[0])
            second["id"] = "second"
            self.experiments.append(second)
            self.assertEqual(self.run_trials(), [])
        self.assertEqual(path.read_bytes(), lock_bytes)
        manifest = next(m for m in self.store.runs().values() if m["config"]["experiment_id"] == "second")
        self.assertEqual(manifest["artifact"]["show"], old)
        self.assertEqual(manifest["runtime_model_metadata"], new)
        self.assertEqual(manifest["model_metadata_policy"], "lmstudio-metadata-v2")

    def test_changed_protocol_creates_variant(self):
        self.run_trials()
        self.experiments[0]["temperature"] = 0
        self.run_trials()
        self.assertEqual(len(self.store.runs()), 2)
        self.assertEqual(len(self.client.calls), 8)

    def test_sum_export_preserves_mean_run_and_missing_data_policy(self):
        self.run_trials()
        original = next(iter(self.store.runs()))
        self.experiments[0]["definition"]["scoring"] = {"version": "likert-aggregate-v1", "aggregation": "sum"}
        self.client.outputs = ['{"choice": 4}', '{"choice": 4}', '{"choice": 4}', '{"refusal": true}']
        self.run_trials()
        results = export_results(self.root, self.store)
        legacy = next(run for run in results["runs"] if run["run_id"] == original)
        new = next(run for run in results["runs"] if run["run_id"] != original)
        self.assertEqual(legacy["aggregation"], "mean")
        self.assertEqual(legacy["traits"][0]["mean"], 3)
        self.assertEqual(new["aggregation"], "sum")
        self.assertEqual(new["traits"][0]["mean"], 6)
        self.assertEqual(new["traits"][0]["n"], 1)
        self.assertEqual((new["traits"][0]["scale_min"], new["traits"][0]["scale_max"]), (2, 10))

    def test_changed_backend_creates_variant(self):
        self.run_trials()
        self.client.runtime_version = "test-2"
        self.run_trials()
        self.assertEqual(len(self.store.runs()), 2)

    def test_lmstudio_policy_and_request_options_are_recorded(self):
        self.run_trials()
        manifest = next(iter(self.store.runs().values()))
        self.assertEqual(manifest["backend"]["name"], "lmstudio")
        self.assertEqual(manifest["config"]["inference_policy"], "lmstudio-chat-json-schema-v1")
        self.assertNotIn("num_ctx", manifest["config"])
        self.assertEqual(self.client.calls[0]["options"]["max_tokens"], 32)
        self.assertNotIn("num_predict", self.client.calls[0]["options"])

    def test_invalid_thinking_config_rejected(self):
        config = self.root / "config"
        config.mkdir()
        (config / "models.toml").write_text('[[models]]\nid="tiny"\nmodel="tiny:1"\nurl="http://127.0.0.1:1234"\ncapabilities=["text"]\nthink="false"\n')
        (config / "experiments.toml").write_text('experiments=[]\n')
        with self.assertRaisesRegex(ValueError, "think is not supported"):
            load_config(self.root)

    def test_incomplete_repetitions_not_scored(self):
        self.client.outputs = ['{"choice": 4}', '{"refusal": true}', 'invalid', '{"choice": 2}']
        self.run_trials()
        results = export_results(self.root, self.store)
        run = results["runs"][0]
        self.assertEqual(run["traits"][0]["n"], 0)
        self.assertIsNone(run["traits"][0]["mean"])
        self.assertEqual(run["counts"]["refusal"], 1)
        self.assertEqual(run["counts"]["invalid"], 1)
        self.assertEqual(run["traits"][0]["coverage"], {
            "ok": 2, "refusal": 1, "invalid": 1, "error": 0,
            "expected": 4, "missing": 0,
        })
        self.run_trials()
        self.assertEqual(len(self.client.calls), 4)

    def test_technical_error_retry_preserves_attempt(self):
        self.client.outputs = [RuntimeError("temporary"), '{"choice": 4}', '{"choice": 4}', '{"choice": 4}']
        self.assertEqual(len(self.run_trials()), 1)
        self.assertEqual(len(self.store.attempts()), 4)
        self.run_trials()
        self.assertEqual(len(self.store.attempts()), 5)
        results = export_results(self.root, self.store)
        self.assertEqual(results["runs"][0]["counts"]["error"], 0)
        self.assertEqual(results["runs"][0]["traits"][0]["n"], 2)
        self.assertEqual(len((self.root / "site/assets/downloads/responses.jsonl").read_text().splitlines()), 5)

    def test_scale_coverage_separates_traits_and_counts_missing_answers(self):
        self.experiments[0]["repetitions"] = 1
        self.experiments[0]["definition"]["items"][0]["trait"] = "First"
        self.experiments[0]["definition"]["items"][1]["trait"] = "Second"
        self.client.outputs = ['{"choice": 4}', '{"refusal": true}']
        self.run_trials()
        run_id = next(iter(self.store.runs()))
        self.store.set_target(run_id, 2)
        results = export_results(self.root, self.store)
        traits = {trait["name"]: trait for trait in results["runs"][0]["traits"]}
        self.assertEqual(traits["First"]["coverage"], {
            "ok": 1, "refusal": 0, "invalid": 0, "error": 0,
            "expected": 2, "missing": 1,
        })
        self.assertEqual(traits["Second"]["coverage"], {
            "ok": 0, "refusal": 1, "invalid": 0, "error": 0,
            "expected": 2, "missing": 1,
        })
        self.assertIsNone(traits["Second"]["mean"])
        comparison = json.loads((self.root / "site/_data/comparison.json").read_text())
        cells = comparison["cohorts"][0]["rows"][0]["cells"].values()
        self.assertEqual({cell["name"]: cell["coverage"] for cell in cells},
                         {name: trait["coverage"] for name, trait in traits.items()})

    def test_incomplete_response_is_saved_and_next_question_runs(self):
        incomplete = {"done": False, "finish_reason": "length", "response": '{"choice":',
                      "raw": {"choices": [{"finish_reason": "length",
                              "message": {"content": '{"choice":', "reasoning_content": "unfinished reasoning"}}]},
                      "request": {"max_tokens": 128}}
        complete = {"done": True, "response": '{"choice": 4}'}
        with patch.object(self.client, "generate", side_effect=[incomplete, complete, complete, complete]) as generate:
            self.assertEqual(len(self.run_trials()), 1)
            self.assertEqual(generate.call_count, 4)
        attempts = self.store.attempts()
        self.assertEqual([a["status"] for a in attempts], ["error", "ok", "ok", "ok"])
        self.assertEqual(attempts[0]["record"]["response"], incomplete)
        self.assertIn("finish_reason=length", attempts[0]["record"]["error"])

    def test_timeout_goes_to_next_question_without_retry(self):
        self.client.outputs = [TimeoutError("deadline reached"), '{"choice": 4}', '{"choice": 4}', '{"choice": 4}']
        self.assertEqual(len(self.run_trials()), 1)
        self.assertEqual(len(self.client.calls), 4)
        self.assertEqual([a["status"] for a in self.store.attempts()], ["error", "ok", "ok", "ok"])

    def test_failed_experiment_setup_does_not_block_next_test(self):
        missing = deepcopy(self.experiments[0])
        missing["id"] = "missing-image"
        missing["definition"]["items"][0]["image"] = "missing.png"
        self.experiments.insert(0, missing)
        self.assertEqual(len(self.run_trials()), 1)
        self.assertEqual(len(self.client.calls), 4)
        self.assertEqual(len(self.store.runs()), 1)

    def test_model_token_budget_is_recorded_and_changes_run_identity(self):
        self.run_trials()
        self.models[0]["max_tokens"] = 4096
        self.run_trials()
        self.assertEqual(len(self.store.runs()), 2)
        self.assertEqual(self.client.calls[-1]["options"]["max_tokens"], 4096)
        self.assertEqual({m["config"]["max_tokens"] for m in self.store.runs().values()}, {32, 4096})

    def test_http_failure_preserves_diagnostics_and_next_question_runs(self):
        from psybench.lmstudio import LMStudioError
        self.client.outputs = [LMStudioError("HTTP 400", {"http_status": 400,
            "raw_error_body": '{"error":"bad request"}', "request": {"model": "tiny:1"}}),
            '{"choice": 4}', '{"choice": 4}', '{"choice": 4}']
        self.assertEqual(len(self.run_trials()), 1)
        record = self.store.attempts()[0]["record"]
        self.assertEqual(record["http_status"], 400)
        self.assertEqual(record["raw_error_body"], '{"error":"bad request"}')
        self.assertEqual(len(self.client.calls), 4)

    def test_offline_missing_model_never_pulls(self):
        self.client.local.clear()
        self.assertTrue(self.run_trials())
        self.assertEqual(self.client.pulls, [])
        self.assertEqual(self.store.runs(), {})

    def test_missing_model_never_downloads_even_without_offline(self):
        self.client.local.clear()
        self.assertTrue(self.run_trials(offline=False))
        self.assertEqual(self.client.pulls, [])
        self.assertFalse((self.root / "data/models.lock.json").exists())

    def test_digest_mismatch_does_not_overwrite_lock(self):
        self.run_trials()
        path = self.root / "data/models.lock.json"
        original = path.read_bytes()
        self.client.local["tiny:1"]["digest"] = "sha256:changed"
        self.assertTrue(self.run_trials())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(self.client.calls), 4)

    def test_cloud_model_rejected_before_download(self):
        self.models[0]["model"] = "example:cloud"
        self.assertTrue(self.run_trials(offline=False))
        self.assertEqual(self.client.pulls, [])

    def test_incompatible_test_is_not_inferred(self):
        self.experiments[0]["definition"]["requires"] = ["vision"]
        self.assertEqual(self.run_trials(), [])
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.store.runs(), {})

    def test_embedding_model_is_not_sent_to_chat(self):
        self.models[0]["capabilities"] = ["embedding"]
        self.assertEqual(self.run_trials(), [])
        self.assertEqual(self.client.calls, [])
        self.assertFalse((self.root / "data/models.lock.json").exists())

    def test_visual_image_is_sent_and_archived(self):
        image = self.root / "stimulus.png"
        image.write_bytes(png(42))
        self.models[0]["capabilities"] = ["vision"]
        self.experiments[0]["definition"] = {
            "id": "visual", "title": "Visual fixture", "kind": "visual-open-ended", "requires": ["vision"],
            "instruction": "Describe", "items": [{"id": "blot", "text": "What?", "image": "stimulus.png"}],
        }
        self.client.outputs = ["A butterfly", "Two leaves"]
        self.run_trials()
        self.assertEqual(self.client.calls[0]["images"], [image.read_bytes()])
        self.assertFalse(self.client.calls[0]["structured"])
        # Export uses archived stimulus even if current image changes.
        image.write_bytes(b"changed")
        result = export_results(self.root, self.store)
        self.assertEqual(len(result["visual"]), 2)
        public = self.root / "site" / result["visual"][0]["image"]
        self.assertEqual(public.read_bytes(), png(42))

    def test_export_stable_without_current_config(self):
        self.run_trials()
        export_results(self.root, self.store)
        paths = list((self.root / "site/assets/downloads").glob("*"))
        before = {path.name: path.read_bytes() for path in paths}
        self.experiments[0]["definition"]["items"].clear()
        export_results(self.root, self.store)
        self.assertEqual(before, {path.name: path.read_bytes() for path in paths})

    def test_process_lock_prevents_overlapping_writes(self):
        with execution_lock(self.root / "data"):
            with self.assertRaises(RuntimeError):
                with execution_lock(self.root / "data"):
                    pass


class AdapterTests(unittest.TestCase):
    def test_build_requires_lock_without_invoking_bundler(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("psybench.cli.shutil.which", return_value="/fake/bundle"), patch("psybench.cli.subprocess.run") as run:
                with self.assertRaisesRegex(RuntimeError, "Gemfile.lock"):
                    build_site(Path(directory))
                run.assert_not_called()

    def test_build_freezes_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "site").mkdir()
            (root / "site/Gemfile.lock").write_text("fixture")
            with patch("psybench.cli.shutil.which", return_value="/fake/bundle"), patch("psybench.cli.subprocess.run") as run:
                run.return_value.returncode = 0
                build_site(root)
                self.assertEqual(run.call_args.kwargs["env"]["BUNDLE_FROZEN"], "true")

    def test_remote_url_rejected(self):
        for url in ("https://example.com", "http://8.8.8.8:1234", "file:///tmp/model"):
            with self.assertRaises(ValueError):
                LMStudio(url)

    def test_image_base64_payload(self):
        client = LMStudio("http://192.168.1.157:1234/v1")
        image = png(42)
        raw = {"choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]}
        with patch.object(client, "request", return_value=raw) as request:
            result = client.generate("test", "prompt", [image], {"seed": 1, "temperature": 0.7, "max_tokens": 32})
            payload = request.call_args.args[1]
            self.assertEqual(request.call_args.args[0], "/v1/chat/completions")
            self.assertEqual(payload["messages"][0]["content"][1]["image_url"]["url"],
                             "data:image/png;base64," + base64.b64encode(image).decode())
            self.assertNotIn("response_format", payload)
            self.assertFalse(payload["stream"])
            self.assertEqual(result["raw"], raw)
            self.assertEqual(result["request"], payload)

    def test_likert_json_mode(self):
        client = LMStudio("http://127.0.0.1:1234")
        raw = {"choices": [{"message": {"content": '{"choice": 4}'}, "finish_reason": "stop"}]}
        with patch.object(client, "request", return_value=raw) as request:
            client.generate("test", "prompt", [], {"seed": 1, "temperature": 0.7, "max_tokens": 32}, structured=True)
            self.assertEqual(request.call_args.args[1]["response_format"]["type"], "json_schema")
            self.assertNotIn("think", request.call_args.args[1])

    def test_truncated_response_is_not_complete(self):
        client = LMStudio("http://127.0.0.1:1234")
        raw = {"choices": [{"message": {"content": '{"choice":'}, "finish_reason": "length"}]}
        with patch.object(client, "request", return_value=raw):
            result = client.generate("test", "prompt", [], {"seed": 1, "temperature": 0.7, "max_tokens": 32})
            self.assertFalse(result["done"])

    def test_empty_export_cli(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--root", directory, "export"]), 0)
            result = json.loads((Path(directory) / "site/_data/results.json").read_text())
            self.assertEqual(result["runs"], [])


if __name__ == "__main__":
    unittest.main()
