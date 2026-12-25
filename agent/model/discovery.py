"""Refresh the model directory from provider /models endpoints."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from typing import Any
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .providers import deepseek, gpt


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_json(url: str, api_key: str, timeout: float = 8) -> dict[str, Any]:
    request = Request(url, headers={"Authorization": f"Bearer {api_key}"})
    with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout) as response:
        return json.loads(response.read())


def _normalize(provider: str, raw: dict[str, Any]) -> dict[str, Any]:
    if provider == "gpt":
        model = gpt.normalize_model(raw)
    elif provider == "deepseek":
        model = deepseek.normalize_model(raw)
    else:
        identifier = raw.get("id") or raw.get("model") or raw.get("name")
        model = {"id": identifier, "name": raw.get("name", identifier)}

    modalities = raw.get("input_modalities")
    if isinstance(modalities, list):
        normalized = list(dict.fromkeys(value.strip().lower() for value in modalities
                                        if isinstance(value, str) and value.strip()))
        if normalized or not modalities:
            model["input_modalities"] = normalized
    for capability in ("vision", "video", "dedicated_route"):
        if isinstance(raw.get(capability), bool):
            model[capability] = raw[capability]
    return model


def _reasoning_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    levels = raw.get("reasoning_efforts")
    if not isinstance(levels, list):
        return {}
    levels = list(dict.fromkeys(level.strip() for level in levels if isinstance(level, str) and level.strip()))
    if not levels:
        return {}
    metadata = {"reasoning_efforts": levels}
    default = raw.get("default_reasoning_effort")
    if default in levels:
        metadata["default_reasoning_effort"] = default
    return metadata


def _ready(raw: dict, config: dict) -> bool:
    status = raw.get("status")
    return not config.get("require_loaded") or (isinstance(status, dict) and status.get("value") == "loaded")


def refresh_catalog(catalog, timeout: float = 8) -> dict[str, str]:
    # Publish one complete snapshot; readers keep the previous list during refresh.
    with catalog._lock:
        snapshot = catalog.read_config()
        results = {}
        def refresh(config):
            key_name = config.get("api_key_env")
            key = (os.getenv(key_name) if key_name else None) or config.get("api_key_default", "")
            base = os.getenv(config.get("base_url_env", "")) or config["base_url"]
            return get_json(base.rstrip("/") + "/models", key, timeout)

        with ThreadPoolExecutor(max_workers=max(1, len(snapshot["providers"]))) as pool:
            futures = {pool.submit(refresh, config): name
                       for name, config in snapshot["providers"].items()}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    config = snapshot["providers"][name]
                    models = [{**_normalize(config.get("adapter", name), raw), **_reasoning_metadata(raw)}
                              for raw in future.result().get("data", [])
                              if isinstance(raw, dict) and _ready(raw, config)]
                    default_protocol = (config.get("defaults") or {}).get("protocol", "chat_completions")
                    overrides = config.get("models") or {}
                    snapshot["discovered"][name] = [item for item in models if item.get("id") and item.get(
                        (overrides.get(item["id"]) or {}).get("protocol", default_protocol), True)]
                    results[name] = "ok"
                except Exception as exc:
                    results[name] = f"error: {exc}"
        catalog._state.update(snapshot)
        return results
