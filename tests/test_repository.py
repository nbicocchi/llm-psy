"""Repository configuration and publication defaults; no research data are modified."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from psybench.core import load_config


ROOT = Path(__file__).resolve().parents[1]


class RepositoryTests(unittest.TestCase):
    def test_current_models_are_lmstudio_inventory(self):
        models, _, _ = load_config(ROOT)
        self.assertTrue(models)
        for model in models:
            with self.subTest(model=model["id"]):
                self.assertTrue(model["model"])
                self.assertTrue(model["url"])
                self.assertTrue(set(model["capabilities"]) <= {"text", "vision", "embedding"})

    def test_trial_count_respects_model_capabilities(self):
        models, experiments, _ = load_config(ROOT)
        total = sum(len(experiment["definition"]["items"]) * experiment["repetitions"]
                    for model in models for experiment in experiments
                    if set(experiment["definition"]["requires"]) <= set(model["capabilities"]))
        from psybench.catalog import export_catalog
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            with patch("psybench.catalog.load_config", return_value=(models, experiments, {})):
                catalog = export_catalog(Path(directory))
        self.assertEqual(catalog["planned_trials"], total)

    @unittest.skipUnless(shutil.which("git"), "Git is needed to verify ignore semantics")
    def test_private_and_derived_files_are_ignored_but_sources_are_not(self):
        private = [
            "data/results.sqlite3", "data/models.lock.json", "data/stimuli/example.jpg",
            "site/assets/downloads/responses.jsonl", "site/assets/downloads/manifests.json",
            "site/assets/stimuli/example.jpg", "site/_data/results.json", "site/_data/comparison.json",
            "site/_data/model_profiles.json", "site/_data/catalog.json", "site/_data/stimuli.json",
            "site/_data/publication.json",
            "site/_site/index.html", "site/.jekyll-metadata", "site/vendor/bundle/file.rb",
            "site/.bundle/config", "papers/reference.pdf", ".env", ".env.local", "psybench/__pycache__/core.pyc",
        ]
        sources = [
            "README.md", "THIRD_PARTY_NOTICES.md", "papers/README.md", "config/models.toml",
            "assets/questionnaires/bfi.json", "psybench/core.py", "site/Gemfile.lock", ".env.example",
            "assets/rorschach/manifest.json", "site/assets/rorschach/plate-01.jpg",
            "site/_data/rorschach.json",
            ".github/workflows/checks.yml",
            "publication/results.json", "publication/manifests.json", "netlify.toml",
        ]
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "--quiet", directory], check=True, capture_output=True)
            shutil.copyfile(ROOT / ".gitignore", Path(directory) / ".gitignore")
            result = subprocess.run(
                ["git", "-C", directory, "-c", "core.excludesFile=/dev/null", "check-ignore", "--stdin"],
                input="\n".join(private + sources) + "\n", capture_output=True, text=True, check=True,
            )
            self.assertEqual(set(result.stdout.splitlines()), set(private))
