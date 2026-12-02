"""LM Studio LAN adapter. Never downloads models or changes server settings."""

import base64
from contextlib import contextmanager
import ipaddress
import json
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .core import fingerprint
from .log import event


class LMStudioError(RuntimeError):
    def __init__(self, message, record=None):
        super().__init__(message)
        self.record = record or {}


@contextmanager
def request_deadline(seconds):
    """Bound the entire HTTP exchange, not just individual socket reads."""
    if threading.current_thread() is not threading.main_thread():
        raise LMStudioError("LM Studio requests must run on the runner's main thread")
    previous_handler = signal.getsignal(signal.SIGALRM)
    started = time.monotonic()

    def expired(signum, frame):
        raise TimeoutError(f"LM Studio request exceeded {seconds:g} seconds")

    signal.signal(signal.SIGALRM, expired)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            signal.setitimer(signal.ITIMER_REAL,
                             max(0.001, previous_timer[0] - (time.monotonic() - started)),
                             previous_timer[1])


def metadata_identity(metadata):
    """lmstudio-metadata-v2: exclude transient load state, not artifact metadata.

    LM Studio omits loaded_context_length when a model is unloaded. It is
    a runtime setting, unlike max_context_length (a model capability).
    Keep unknown fields in the identity so new artifact metadata fails closed.
    Raw inventory, including these excluded fields, is retained separately.
    """
    return {key: value for key, value in metadata.items()
            if key not in {"state", "loaded_instances", "loaded_context_length"}}


class LMStudio:
    def __init__(self, url, timeout=120):
        parsed = urllib.parse.urlparse(url)
        try:
            address = ipaddress.ip_address(parsed.hostname)
            local = address.is_loopback or any(address in ipaddress.ip_network(network)
                for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        except ValueError:
            local = parsed.hostname == "localhost"
        if (parsed.scheme != "http" or not local or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in {"", "/", "/v1", "/v1/"}):
            raise ValueError("LM Studio URL must be an HTTP loopback or private LAN address")
        self.url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
            raise ValueError("LM Studio timeout must be between 0 and 3600 seconds")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, path, payload=None):
        context = {"method": "GET" if payload is None else "POST", "url": self.url + path}
        if isinstance(payload, dict) and "model" in payload:
            context["model"] = payload["model"]
        event("http.request.started", **context, timeout_seconds=self.timeout)
        started = time.monotonic()
        try:
            with request_deadline(self.timeout):
                result = self._request(path, payload)
        except Exception as exc:
            event("http.request.failed", level="ERROR", **context,
                  elapsed_seconds=round(time.monotonic() - started, 3),
                  error_type=type(exc).__name__, error=str(exc))
            raise
        except KeyboardInterrupt:
            event("http.request.interrupted", level="WARNING", **context,
                  elapsed_seconds=round(time.monotonic() - started, 3),
                  message="Client interrupted; server-side generation may still be running")
            raise
        event("http.response.received", **context,
              elapsed_seconds=round(time.monotonic() - started, 3))
        return result

    def _request(self, path, payload=None):
        body = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            self.url + path, data=body, headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                try:
                    return json.loads(body)
                except ValueError as exc:
                    raise LMStudioError(f"LM Studio {path}: invalid JSON",
                                        {"raw_error_body": body}) from exc
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            raise LMStudioError(f"LM Studio {path}: HTTP {exc.code}: {body[:500]}",
                                {"http_status": exc.code, "raw_error_body": body}) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LMStudioError(f"LM Studio {path}: {exc}") from exc

    def version(self):
        # The inventory API does not expose the application/runtime version.
        return "api-v0; runtime-version-unreported"

    def models(self):
        result = {}
        for model in self.request("/api/v0/models")["data"]:
            # This is deliberately labelled as inventory identity, NOT weights verification.
            identity = metadata_identity(model)
            result[model["id"]] = {
                "digest": "lmstudio-inventory-sha256:" + fingerprint(identity),
                "details": {
                    "identity_policy": "lmstudio-inventory-identity-v2",
                    "weights_verified": False,
                    "quantization_level": model.get("quantization"),
                    "family": model.get("arch"), "format": model.get("compatibility_type"),
                },
                "metadata": model,
            }
        return result

    def show(self, name):
        models = self.models()
        if name not in models:
            raise RuntimeError(f"Model {name} is not available in LM Studio")
        return models[name]["metadata"]

    def generate(self, name, prompt, images, options, structured=False):
        content = [{"type": "text", "text": prompt}]
        for image in images:
            if image.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif image.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            else:
                raise ValueError("Only PNG and JPEG stimuli are supported")
            content.append({"type": "image_url", "image_url": {
                "url": f"data:{mime};base64," + base64.b64encode(image).decode()}})
        payload = {
            "model": name, "messages": [{"role": "user", "content": content}],
            "stream": False,
            "seed": options["seed"], "temperature": options["temperature"],
            "max_tokens": options["max_tokens"],
        }
        if structured:
            payload["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "questionnaire_answer", "strict": True,
                "schema": {"oneOf": [
                    {"type": "object", "properties": {"choice": {"type": "integer"}},
                     "required": ["choice"], "additionalProperties": False},
                    {"type": "object", "properties": {"refusal": {"type": "boolean", "const": True}},
                     "required": ["refusal"], "additionalProperties": False},
                ]}}}
        try:
            raw = self.request("/v1/chat/completions", payload)
        except Exception as exc:
            record = getattr(exc, "record", {}) | {"request": payload}
            raise LMStudioError(str(exc), record) from exc
        result = {"done": False, "response": "", "raw": raw, "request": payload}
        choices = raw.get("choices") if isinstance(raw, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return result | {"error": "LM Studio returned no completion choices"}
        choice = choices[0]
        message = choice.get("message")
        text = message.get("content") if isinstance(message, dict) else None
        result["finish_reason"] = choice.get("finish_reason")
        if not isinstance(text, str):
            return result | {"error": "LM Studio returned no textual answer"}
        return result | {"done": choice.get("finish_reason") == "stop", "response": text}
