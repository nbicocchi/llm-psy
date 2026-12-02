# Working on Local Model Observatory

## Scope and architecture

- Python 3.11+ standard library only for the runner. Entry point: `python3 -m psybench`.
- `config/models.toml` and `config/experiments.toml` are the researcher's entry points.
- LM Studio is the only implemented inference adapter. Keep its HTTP details in `psybench/lmstudio.py`.
- SQLite in `data/` is authoritative; CSV, JSONL and `site/_data/results.json` are derived.
- `site/` is Jekyll with local assets only: no CDN, tracking, remote fonts or runtime API calls.
- All website content must be in English, including metadata, navigation, accessibility labels and empty states. Preserve raw research responses unchanged.
- Runtime support currently targets Linux/macOS (`fcntl` process lock).

## Repository layout and configuration

- Questionnaire definitions live in `assets/questionnaires/`; configuration paths are relative to the project root.
- Maintenance scripts live in `assets/scripts/`. When resolving the root from these scripts, use `Path(__file__).resolve().parents[2]`.
- Source images and provenance live in `assets/rorschach/` and `assets/blots-organic/`. `data/stimuli/` contains content-addressed copies retained for recorded experiments, not model responses.
- Each `[[models]]` entry in `config/models.toml` defines a unique `id`, the exact server-advertised `model`, its own LM Studio `url`, and `capabilities`. Instances belong to model configuration, not hardcoded runner addresses or `config/experiments.toml`.
- Current configuration targets LM Studio on `http://127.0.0.1:1234` with nine models: Qwen3, Ministral Instruct, DeepSeek R1 Distill, Qwen2.5 Coder, Nemotron Nano, Gemma 4, Gemma 3, Mistral Nemo and Qwen3.5. Every configured `id` equals its exact `model` name, without added `lmstudio-`, `-local` or policy suffixes. Treat the TOML file as authoritative; do not restore or add models automatically.
- Multiple LM Studio instances are supported via per-model URLs. Use distinct model IDs for the same model on different servers. URLs currently accept HTTP loopback or private IPv4 LAN addresses, not arbitrary public endpoints.
- `config/experiments.toml` defines the experiments and shared runtime timeout. Context length, model loading/unloading and reasoning settings are managed by the LM Studio operator; the runner does not set them.
- The current selection contains 15 English Likert experiments, all with `repetitions = 1`: SD3, BFI, SWLS, FS, IPIP50 and ten IPIP facet questionnaires. Keep one repetition unless the user requests otherwise. Visual questionnaires and stimuli remain supported assets but are not enabled experiments; do not re-enable them automatically.
- An optional per-model `max_tokens` overrides experiment token limits and is stored in protocol configuration/run identity. All currently configured models use `max_tokens = 4096`. This budget does not guarantee completion before the request deadline.
- Embedding-only entries are supported in configuration via `capabilities = ["embedding"]`, but none are currently configured. They are N/A for text/vision experiments; there is no embedding benchmark or embeddings inference adapter.
- Do not hardcode the number of configured models, their URLs, or total planned trials in implementation or tests. Use explicit temporary fixtures to test multi-instance routing.

## Commands

```bash
python3 -m psybench validate
python3 -m unittest discover -s tests -v
python3 assets/scripts/prepare_rorschach.py --verify
node --test tests/comparison.test.cjs
# Requires explicit inference authorization:
python3 -m psybench run --no-build
python3 -m psybench run --no-build --log-file /tmp/opencode/my-run.log
tail -f /tmp/opencode/my-run.log
python3 -m psybench run --model qwen/qwen3-14b --experiment bfi-en-v1 --no-build
# Writes derived local exports; do not run while another runner owns the lock:
python3 -m psybench export
# Stimulus generation writes assets; preserve modified stimuli:
python3 assets/scripts/generate_organic_blots.py
# Within site/, after Ruby dependencies have been installed:
bundle exec jekyll build
```

Do not run actual inference, download models, install dependencies or publish results without explicit user authorization for that step. Tests use fake backends and temporary directories, not the researcher's LM Studio instance. Never create invented benchmark results in the real archive or published site data.

## Execution and LM Studio API

- A default `run` considers all configured models and experiments, executes compatible pairs sequentially, and skips completed trials. `--model` and `--experiment` can each be repeated to restrict selection.
- Model downloads are never automatic. `--offline` remains a compatibility flag and still permits inference requests to the configured LAN server.
- `run --no-build` saves SQLite observations and regenerates derived exports, but does not build Jekyll or publish the site.
- Inventory and metadata come from `GET /api/v0/models`; inference uses `POST /v1/chat/completions`. Read-only inventory checks do not authorize inference or model loading.
- The runner selects models through the chat request's `model` field; it does not call load/unload endpoints or set GPU offload. LM Studio can load the requested model on demand when JIT loading is enabled, using its own per-model settings. Do not assume one model's load settings apply to another.
- The operator's inference GPU is an NVIDIA RTX 3060 with 12 GB VRAM. Qwen3 GPU offload is set to 40 layers, with approximately 10 GB VRAM occupied as reported by the operator. Treat this as operational context, not a hardcoded setting or measured server metadata. Check each model's quantization, context and VRAM requirements before changing load settings; partial CPU offload can severely reduce throughput.
- The inference policy is `lmstudio-chat-json-schema-v1`: Likert requests use a choice/refusal JSON Schema, and visual requests send local PNG/JPEG data URLs. Preserve full returned API payloads and successful outgoing request payloads, including reasoning fields when returned.
- HTTP requests have a total deadline (`runtime.timeout`, currently 120 seconds), in addition to socket timeouts. The Unix deadline implementation runs on the main thread. A timeout or failed question is recorded once and execution proceeds to the next question without an immediate retry. A failed experiment setup or instance must not prevent later independent tests/models from running.
- Save incomplete/malformed responses before validating them, including raw payload, reasoning, finish reason and request. Preserve HTTP error status/body and log the actual error, not only `error`. Incomplete responses remain unscored technical errors; do not score partial JSON as a complete answer. A later explicitly requested run may retry technical errors.
- Use `psybench/log.py` events for CLI, runner and HTTP progress. Detailed file events use UTC ISO-8601 millisecond timestamps, levels, event names and JSON-escaped key/value fields, flushed immediately. Log request starts BEFORE waiting, then responses/failures, persistence, skips, experiment summaries, exports and interruption. Include model/server/test/item/repetition, trial progress, elapsed time, token budget, timeout, answer text and finish reason. Never log image base64; log hash/byte size instead. Logs contain research prompts/responses and must not be published automatically. Full raw payloads remain in SQLite; event logs omit reasoning bodies.
- Terminal output uses local-time ISO-8601 millisecond timestamps and concise model/test/request status messages, including `Repetition n/total` on the same request status line, without prompts or answer bodies in per-question progress. Detailed question events include both `repetition` and `repetitions`. Request starts and skips are detail-only file events; experiment summaries include skipped counts. Preserve this distinction rather than printing detailed research events to the terminal.
- `run` appends detailed events to `/tmp/opencode/psybench.log` by default, using Python's standard logging file handler, while retaining concise terminal output. Override with `--log-file PATH` and follow with `tail -f PATH`. Create parent directories as needed; do not truncate existing logs. File logging is scoped to the CLI invocation so repeated calls do not accumulate handlers. Tests must choose log paths in their temporary directories.
- Server URLs participate in run identity. Never resume another instance's run merely because its model name or metadata match.
- LM Studio's current inventory API does not expose the runtime version or weights checksum. Record the runtime version as unreported; do not invent one. Hardware snapshots describe the runner client, not the inference server.
- Changing server-side weights, runtime, context, templates or reasoning settings may not change inventory metadata. Use a new model ID after such changes rather than silently resuming an existing run.
- Do not start overlapping runner/export processes. While a background run is active, leave its database, model locks and stimuli alone; wait for its completion notification rather than polling.

## Data integrity

- Never delete, overwrite or reset researcher results, model locks or modified stimuli.
- Attempts are append-only. Technical errors may be retried; refusals and invalid answers are terminal observations.
- Preserve prompts, raw responses, options, image hashes and runtime/model metadata.
- Do not change scoring or prompt semantics without bumping `PROTOCOL` (or a dedicated versioned policy) and adding tests. Historical run configurations must remain interpretable.
- Repetition count is not protocol identity: increasing it adds missing trials.
- Model identities must be checked against the lock, including in offline mode. Do not silently update locks on mismatch. LM Studio uses `lmstudio-inventory-identity-v2` and manifest policy `lmstudio-metadata-v2`: exclude `state`, `loaded_instances` and `loaded_context_length` from artifact identity, retaining raw runtime metadata separately. Keep `max_context_length` and unknown metadata in identity. Loaded/unloaded transitions must not change artifact identity or rewrite an existing lock. The advertised metadata hash is NOT a weights checksum; preserve `weights_verified = false` and disclose that weight replacement with identical metadata cannot be detected.
- Incompatible model/test pairs are N/A, not zero scores. Missing answers never become neutral answers.
- Export must use stored manifests, not current questionnaires, so historical runs stay reproducible.
- Do not pool different runtime/protocol/model variants under one score.
- Likert questionnaires default to mean scoring; explicit `likert-aggregate-v1` policies support mean or sum and belong to questionnaire identity. Keep displayed score ranges and CSV aggregation labels correct.
- The website catalog is derived from current configuration separately from historical results. Configured tests without inference must not be presented as measured results.

## Scientific interpretation

These are questionnaire-response experiments, not clinical diagnoses or proof of machine personality, well-being, deception or safety. Keep coverage and complete-repetition counts visible. Original synthetic inkblots have no validated psychological scoring. Questionnaire sources and licensing caveats must remain documented. Do not claim an exact replication of the paper: this protocol uses JSON choices and cyclic option orders.

## Verification

Add regression tests for identity/resume behavior, reverse scoring, incomplete runs, errors, lock mismatches, image delivery and exports. Test per-model server routing, selected-model isolation, endpoint changes, missing/invalid URLs and embedding incompatibility using fake clients. `tests/test_lmstudio_configuration.py` covers configuration-to-runner integration.

`tests/test_model_metadata.py` covers loaded/unloaded inventory transitions, optional loaded-context metadata, raw metadata preservation and fail-closed checks for artifact changes. Tests concerning enabled experiments must respect the current Likert-only selection; do not restore visual experiments just to satisfy stale configuration assumptions.

Keep test-generated data outside `data/` and `site/_data/`. CI checks Python 3.11/3.14, offline stimulus verification and the JavaScript comparison tests. Do not equate passing fake-backend tests or inventory checks with verified real inference. State clearly when real inference, JavaScript checks or Ruby/Jekyll builds were not performed.

Do not recreate deleted documentation or publication snapshots as part of unrelated changes. Public builds require an explicitly prepared `publication/` snapshot; local results are not automatically authorized for publication.
