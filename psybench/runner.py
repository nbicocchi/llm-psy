"""Incremental execution with locked model artifacts and isolated item prompts."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import platform
import subprocess
import time
from copy import deepcopy

from . import __version__
from .core import fingerprint, item_score, make_prompt, option_order, parse_response, protocol_config, read_json
from .lmstudio import metadata_identity
from .log import event


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


@contextmanager
def execution_lock(data_dir):
    """Prevent concurrent runner/export processes writing the same archive."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".runner.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another psybench process is using this data directory") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def hardware_snapshot():
    result = {"platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version()}
    try:
        from pathlib import Path
        cpuinfo = Path("/proc/cpuinfo").read_text()
        result["cpu"] = next(line.split(":", 1)[1].strip() for line in cpuinfo.splitlines() if line.startswith("model name"))
        meminfo = Path("/proc/meminfo").read_text()
        result["memory"] = meminfo.splitlines()[0]
    except (OSError, StopIteration):
        result["cpu"] = platform.processor()
    try:
        result["nvidia"] = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        result["nvidia"] = None
    return result


def ensure_model(client, model, lock_path, offline):
    name = model["model"]
    if "cloud" in name.lower():
        raise RuntimeError("Cloud model tags are not allowed in this local-only runner")
    locked = read_json(lock_path) if lock_path.exists() else {}
    previous = locked.get(model["id"])
    if previous and previous["name"] != name:
        raise RuntimeError("Model ID already locked to a different tag; use a new model ID")
    local = client.models()
    if name not in local:
        raise RuntimeError(f"Missing LM Studio model {name}; install it manually. Downloads are never automatic")
    # LM Studio inventory hashes are explicitly labelled, never weights checksums.
    digest = local[name].get("digest") or local[name].get("sha256")
    if not isinstance(digest, str) or not digest:
        raise RuntimeError(f"Missing model identity for {name}")
    if previous and previous["digest"] != digest:
        raise RuntimeError(f"Digest mismatch for {name}; restore the locked artifact or use a new model ID")
    metadata = client.show(name)
    if metadata.get("remote_host") or metadata.get("remote_model"):
        raise RuntimeError("Remote/cloud models are not allowed")
    if "vision" in model["capabilities"]:
        if metadata.get("type") != "vlm":
            raise RuntimeError(f"{name} does not advertise vision support")
    artifact = deepcopy({"name": name, "digest": digest, "details": local[name].get("details", {}), "show": metadata})
    if previous:
        if (fingerprint(metadata_identity(previous["show"])) != fingerprint(metadata_identity(metadata))
                or previous.get("details", {}) != artifact["details"]):
            raise RuntimeError(f"Runtime model metadata changed for {name}; review the lock before continuing")
        # The original artifact remains authoritative: no lock rewrite or new
        # run identity merely because the model was loaded or unloaded.
        return previous
    locked[model["id"]] = artifact
    write_json(lock_path, locked)
    return artifact


def prepare_run(root, model, experiment, runtime, artifact, version, hardware, runtime_metadata):
    q = experiment["definition"]
    config = protocol_config(experiment, runtime)
    if "max_tokens" in model:
        config["max_tokens"] = model["max_tokens"]
    config["inference_policy"] = "lmstudio-chat-json-schema-v1"
    config["context_policy"] = "server-managed; see runtime_model_metadata"
    images = {}
    for item in q["items"]:
        if "image" in item:
            source = root / item["image"]
            content = source.read_bytes()
            images[item["id"]] = content
            stimulus = root / "data/stimuli" / (hashlib.sha256(content).hexdigest() + source.suffix)
            stimulus.parent.mkdir(parents=True, exist_ok=True)
            if not stimulus.exists():
                stimulus.write_bytes(content)
    identity = {
        "config": config, "model_id": model["id"], "artifact": artifact,
        "backend": {"name": "lmstudio", "version": version, "url": model["url"]},
        "hardware": hardware,
        "image_hashes": {key: hashlib.sha256(data).hexdigest() for key, data in images.items()},
    }
    manifest = identity | {
        "run_id": fingerprint(identity), "package_version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "runtime_model_metadata": runtime_metadata,
        "model_metadata_policy": "lmstudio-metadata-v2",
    }
    return manifest, images


def execute(root, store, client, models, experiments, runtime, offline=False, hardware=None):
    event("runner.started", models=len(models), experiments=len(experiments))
    version = client.version()
    event("hardware.snapshot.started", scope="runner-client")
    hardware = hardware if hardware is not None else hardware_snapshot()
    hardware = hardware | {"scope": "runner-client; inference-server hardware unreported"}
    event("hardware.snapshot.completed")
    failures = []
    for model in models:
        model_context = {"model": model["id"], "server": model["url"]}
        event("model.started", **model_context, server_model=model["model"])
        compatible = []
        for experiment in experiments:
            required = set(experiment["definition"]["requires"])
            if required <= set(model["capabilities"]):
                compatible.append(experiment)
            else:
                event("experiment.not_applicable", **model_context,
                      experiment=experiment["id"], required=sorted(required))
        if not compatible:
            continue
        try:
            event("model.identity.checking", **model_context)
            artifact = ensure_model(client, model, root / "data/models.lock.json", offline)
            event("model.identity.checked", **model_context, identity=artifact["digest"])
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            failures.append(f"{model['id']}: {exc}")
            event("model.failed", level="ERROR", **model_context, error=str(exc), next_action="next model")
            continue
        try:
            event("model.metadata.reading", **model_context)
            runtime_metadata = client.show(artifact["name"])
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            failures.append(f"{model['id']}: {exc}")
            event("model.failed", level="ERROR", **model_context, error=str(exc), next_action="next model")
            continue
        for experiment_index, experiment in enumerate(compatible, 1):
            q = experiment["definition"]
            context = model_context | {
                "experiment": experiment["id"],
                "experiment_index": experiment_index,
                "experiment_total": len(compatible),
            }
            event("experiment.preparing", **context, items=len(q["items"]),
                  repetitions=experiment["repetitions"])
            try:
                manifest, images = prepare_run(root, model, experiment, runtime, artifact,
                                               version, hardware, runtime_metadata)
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                failures.append(f"{model['id']}/{experiment['id']}: {exc}")
                event("experiment.failed", level="ERROR", **context, error=str(exc), next_action="next experiment")
                continue
            run_id, config = manifest["run_id"], manifest["config"]
            store.add_run(run_id, manifest)
            store.set_target(run_id, experiment["repetitions"])
            counts = {"ok": 0, "refusal": 0, "invalid": 0, "error": 0, "skipped": 0}
            total = len(q["items"]) * experiment["repetitions"]
            event("experiment.started", **context, run_id=run_id, total_trials=total,
                  max_tokens=config["max_tokens"], timeout_seconds=runtime.get("timeout", 120))
            for repetition in range(experiment["repetitions"]):
                for item_index, item in enumerate(q["items"], 1):
                    trial_context = context | {"item": item["id"], "repetition": repetition + 1,
                                                "repetitions": experiment["repetitions"],
                                                "trial": repetition * len(q["items"]) + item_index,
                                               "total": total}
                    trial_id = fingerprint([run_id, item["id"], repetition])
                    if store.completed(trial_id):
                        counts["skipped"] += 1
                        event("question.skipped", **trial_context, reason="already completed")
                        continue
                    order = option_order(q, item, repetition, config["seed"])
                    prompt = make_prompt(q, item, order)
                    seed = int(fingerprint([config["seed"], item["id"], repetition])[:8], 16) % (2**31)
                    options = {
                        "seed": seed, "temperature": config["temperature"],
                        "max_tokens": config["max_tokens"],
                    }
                    record = {"prompt": prompt, "options": options, "option_order": order,
                              "image_sha256": manifest["image_hashes"].get(item["id"])}
                    event("question.request.started", **trial_context, trial_id=trial_id,
                          options=options, prompt=prompt,
                          image_sha256=record["image_sha256"],
                          image_bytes=len(images.get(item["id"], b"")),
                          message="Waiting for LM Studio response")
                    started = time.monotonic()
                    try:
                        response = client.generate(
                            artifact["name"], prompt,
                            [images[item["id"]]] if item["id"] in images else [],
                            options, structured=q["kind"] == "likert",
                        )
                        record["response"] = response
                        raw = response.get("raw", {})
                        event("question.response.received", **trial_context,
                              elapsed_seconds=round(time.monotonic() - started, 3),
                              finish_reason=response.get("finish_reason"),
                              text=response.get("response"), usage=raw.get("usage") if isinstance(raw, dict) else None)
                        if response.get("error"):
                            raise RuntimeError(response["error"])
                        if response.get("done") is not True:
                            raise RuntimeError("Incomplete inference response: finish_reason="
                                               + str(response.get("finish_reason", "unreported")))
                        text = response.get("response", "")
                        status, choice = parse_response(text, q)
                        record |= {"choice": choice, "score": item_score(choice, item, q)}
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError) as exc:
                        status = "error"
                        record.update(getattr(exc, "record", {}))
                        record["error"] = str(exc)
                        failures.append(f"{model['id']}/{experiment['id']}/{item['id']}: {exc}")
                        event("question.failed", level="ERROR", **trial_context,
                              elapsed_seconds=round(time.monotonic() - started, 3),
                              error_type=type(exc).__name__, error=str(exc), next_action="next question")
                    except KeyboardInterrupt:
                        event("question.interrupted", level="WARNING", **trial_context,
                              elapsed_seconds=round(time.monotonic() - started, 3),
                              message="Stopping; in-flight question is not recorded as a completed answer")
                        raise
                    store.save(trial_id, run_id, item["id"], repetition, status, record)
                    counts[status] += 1
                    event("question.saved", **trial_context, status=status,
                          choice=record.get("choice"), score=record.get("score"),
                          elapsed_seconds=round(time.monotonic() - started, 3))
            event("experiment.completed", **context, run_id=run_id, counts=counts)
        event("model.completed", **model_context)
    event("runner.completed", errors=len(failures))
    return failures
