"""Provider-specific thinking controls for HollowGit's HTTP transports."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from hollowgit.server.cli_llm import REASONING_EFFORTS, is_loopback_host

EFFORT_LEVELS = ("low", "medium", "high")
CUSTOM_REASONING_FORMATS = {"auto", "chat-completions", "openrouter", "ollama", "lmstudio"}
_HOST_PROVIDERS = {
    "api.openai.com": "openai",
    "openrouter.ai": "openrouter",
    "generativelanguage.googleapis.com": "gemini",
    "ollama.com": "ollama",
}
_LOCAL_PORT_PROVIDERS = {11434: "ollama", 1234: "lmstudio"}


def http_reasoning_provider(provider: str, endpoint: str, custom_format: str) -> str:
    if provider != "custom":
        return provider
    if custom_format != "auto":
        return custom_format
    url = urllib.parse.urlsplit(endpoint)
    if url.hostname in _HOST_PROVIDERS:
        return _HOST_PROVIDERS[url.hostname]
    if is_loopback_host(url.hostname):
        try:
            return _LOCAL_PORT_PROVIDERS.get(url.port, "")
        except ValueError:
            pass
    return ""


def local_api_endpoint(chat_endpoint: str, path: str) -> str:
    url = urllib.parse.urlsplit(chat_endpoint)
    prefix = url.path.removesuffix("/v1/chat/completions")
    if prefix == url.path:
        prefix = url.path.removesuffix("/chat/completions")
    return urllib.parse.urlunsplit((url.scheme, url.netloc, prefix + path, "", ""))


def _local_metadata(url: str, api_key: str, payload: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=3.0) as response:
            result = json.loads(response.read(4 * 1024 * 1024))
    except (OSError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def local_reasoning_options(provider: str, endpoint: str, model: str, api_key: str) -> tuple[str, ...]:
    if provider == "ollama":
        data = _local_metadata(local_api_endpoint(endpoint, "/api/show"), api_key, {"model": model})
        thinking = data.get("thinking")
        values = thinking.get("values") if isinstance(thinking, dict) else None
        if not isinstance(values, list):
            if not isinstance(data.get("capabilities"), list) or "thinking" not in data["capabilities"]:
                return ()
            return EFFORT_LEVELS if model.lower().split(":")[0] == "gpt-oss" else ("on", "off")
    else:
        data = _local_metadata(local_api_endpoint(endpoint, "/api/v1/models"), api_key)
        models = data.get("models")
        if not isinstance(models, list):
            return ()
        selected = next((item for item in models if isinstance(item, dict) and item.get("key") == model), {})
        reasoning = selected.get("reasoning")
        values = reasoning.get("allowed_options") if isinstance(reasoning, dict) else None
    if not isinstance(values, list):
        return ()
    options = ["on" if value is True else "off" if value is False else value for value in values]
    return tuple(value for value in options if isinstance(value, str) and value in REASONING_EFFORTS)


def is_openai_reasoning_model(model: str) -> bool:
    return bool(re.match(r"^(?:gpt-[56](?:[.-]|$)|o[134](?:-|$))", model.lower()))


def http_effort_fields(provider: str, model: str, effort: str, local_options: tuple[str, ...]) -> dict:
    if effort == "default":
        return {}
    if provider in {"ollama", "lmstudio"}:
        if effort not in local_options:
            return {}
        if provider == "lmstudio":
            return {"reasoning": effort}
        effort = {"on": "low", "off": "none"}.get(effort, effort)
    if provider == "openrouter":
        if effort in {"on", "off"}:
            return {"reasoning": {"enabled": effort == "on"}}
        return {"reasoning": {"effort": effort}}
    if provider == "openai":
        if not is_openai_reasoning_model(model) or effort in {"on", "off"}:
            return {}
    if provider == "gemini":
        model_name = model.lower().removeprefix("models/")
        if not model_name.startswith(("gemini-2.5", "gemini-3", "gemini-4")):
            return {}
        if effort == "on":
            return {}
        if effort == "off":
            effort = "none"
    if provider == "chat-completions":
        if effort == "on":
            return {}
        if effort == "off":
            effort = "none"
    if provider in {"openai", "gemini", "ollama", "vscode-lm", "chat-completions"}:
        return {"reasoning_effort": effort}
    return {}


def rejected_http_effort(error: urllib.error.HTTPError) -> bool:
    if error.code not in {400, 422}:
        return False
    try:
        with error:
            data = json.loads(error.read(16_384))
    except (OSError, ValueError):
        return False
    detail = json.dumps(data).lower()
    return bool(
        re.search(r"reasoning[ _.-]?(?:effort|level)?|thinking[ _.-]?(?:effort|level|budget)", detail)
        and re.search(r"not supported|unsupported|unknown|unrecognized|invalid|not permitted|does not support|allowed|expected", detail)
    )
