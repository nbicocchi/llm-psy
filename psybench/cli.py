import argparse
import os
from pathlib import Path
import shutil
import subprocess
import time

from .catalog import export_catalog
from .core import load_config
from .export import export_results
from .lmstudio import LMStudio
from .log import DEFAULT_LOG_FILE, event, file_logging
from .publication import install_publication, prepare_publication
from .runner import execute, execution_lock
from .store import Store


def build_site(root, public=False):
    if not shutil.which("bundle"):
        raise RuntimeError("Bundler not found. Install Ruby/Bundler and run `bundle install` in site/, or use --no-build")
    if not (root / "site/Gemfile.lock").is_file():
        raise RuntimeError("Missing site/Gemfile.lock. Run `bundle install` in site/ once, or use --no-build")
    if public:
        install_publication(root)
    # Historical exports remain config-independent; this separate catalog
    # describes currently configured tests, including those not yet run.
    if (root / "config/experiments.toml").is_file():
        export_catalog(root)
    # Frozen mode prevents Bundler from resolving/fetching a missing lock during
    # an otherwise offline build. Dependency preparation is always explicit.
    environment = dict(os.environ, BUNDLE_FROZEN="true")
    command = ["bundle", "exec", "jekyll", "build"]
    if public:
        command += ["--config", "_config.yml,_config.public.yml"]
    result = subprocess.run(command, cwd=root / "site", env=environment)
    if result.returncode:
        raise RuntimeError("Jekyll build failed. Results are saved; after fixing dependencies, run `python3 -m psybench build`")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Incremental local model questionnaire experiments")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Project root (default: current directory)")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run missing trials using models already available in LM Studio")
    run.add_argument("--offline", action="store_true", help="Compatibility flag; model downloads are always forbidden")
    run.add_argument("--model", action="append", help="Model ID; repeat to select multiple")
    run.add_argument("--experiment", action="append", help="Experiment ID; repeat to select multiple")
    run.add_argument("--no-build", action="store_true", help="Export Jekyll data but skip the Ruby build")
    run.add_argument("--log-file", type=Path, default=DEFAULT_LOG_FILE,
                     help=f"Append live events to this file (default: {DEFAULT_LOG_FILE})")
    commands.add_parser("validate", help="Validate all configuration and local stimuli without connecting to LM Studio")
    commands.add_parser("export", help="Regenerate CSV/JSON from SQLite, without inference or config")
    build = commands.add_parser("build", help="Build Jekyll from previously exported data")
    build.add_argument("--public", action="store_true", help="Use the committed public snapshot, without SQLite or inference")
    commands.add_parser("prepare-publication", help="Export the archive and create a redacted snapshot for explicit publication")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "run":
        try:
            with file_logging(args.log_file) as path:
                return execute_command(args, root, log_file=path)
        except OSError as exc:
            event("log.file.failed", level="ERROR", path=str(args.log_file), error=str(exc))
            return 1
    return execute_command(args, root)


def execute_command(args, root, log_file=None):
    started = time.monotonic()
    event("command.started", command=args.command, root=str(root), log_file=str(log_file) if log_file else None)
    try:
        if args.command == "build":
            event("site.build.started", public=args.public)
            build_site(root, public=args.public)
            event("site.build.completed", elapsed_seconds=round(time.monotonic() - started, 3))
            return 0
        if args.command == "validate":
            models, experiments, _ = load_config(root)
            event("configuration.valid", models=len(models), experiments=len(experiments))
            return 0
        event("archive.lock.acquiring", directory=str(root / "data"))
        with execution_lock(root / "data"):
            event("archive.lock.acquired")
            store = Store(root / "data/results.sqlite3")
            try:
                failures = []
                if args.command == "run":
                    models, experiments, runtime = load_config(root)
                    for name, entries, requested in (("model", models, args.model), ("experiment", experiments, args.experiment)):
                        unknown = set(requested or []) - {e["id"] for e in entries}
                        if unknown:
                            raise ValueError(f"Unknown {name} IDs: {', '.join(sorted(unknown))}")
                    models = [m for m in models if not args.model or m["id"] in args.model]
                    experiments = [e for e in experiments if not args.experiment or e["id"] in args.experiment]
                    event("run.selection", models=[m["id"] for m in models],
                          experiments=[e["id"] for e in experiments],
                          timeout_seconds=runtime.get("timeout", 120), build=not args.no_build)
                    for model in models:
                        model_runtime = runtime | {"url": model["url"]}
                        try:
                            client = LMStudio(model["url"], runtime.get("timeout", 120))
                            failures.extend(execute(root, store, client, [model], experiments, model_runtime, args.offline))
                        except (OSError, RuntimeError, ValueError, KeyError) as exc:
                            failures.append(f"{model['id']}: {exc}")
                            event("model.failed", level="ERROR", model=model["id"],
                                  server=model["url"], error=str(exc), next_action="next model")
                event("export.started", source=str(root / "data/results.sqlite3"))
                export_results(root, store)
                event("export.completed")
                if args.command == "prepare-publication":
                    prepare_publication(root)
                if args.command == "run" and not args.no_build:
                    event("site.build.started", public=False)
                    build_site(root)
                    event("site.build.completed")
                if failures:
                    event("command.completed", level="WARNING", errors=len(failures),
                          elapsed_seconds=round(time.monotonic() - started, 3),
                          message="Observations preserved; technical errors can be retried in a later run")
                    return 1
            finally:
                store.close()
        event("command.completed", errors=0, elapsed_seconds=round(time.monotonic() - started, 3))
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        event("command.failed", level="ERROR", error_type=type(exc).__name__, error=str(exc),
              elapsed_seconds=round(time.monotonic() - started, 3))
        return 1
    except KeyboardInterrupt:
        event("command.interrupted", level="WARNING", elapsed_seconds=round(time.monotonic() - started, 3),
              message="Completed trials preserved. Client stopped; server-side generation may still be running")
        return 130
