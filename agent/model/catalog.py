import os
import random
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .providers import create as create_provider
from .http_client import ModelHttpClient


@dataclass(frozen=True)
class ModelTarget:
    provider: str
    name: str
    thinking: str
    reasoning_effort: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "name": self.name,
            "thinking": self.thinking,
            **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
        }


class ModelCatalog:
    def __init__(self, path: Path):
        self.path = path
        self._state = self.read_config()
        self._lock = threading.RLock()
        self._bound_target = None
        self._binding: tuple[Any, Any] | None = None

    def read_config(self) -> dict:
        data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        return {"providers": data.get("providers", {}), "discovered": {},
                "restrict_models": data.get("restrict_models", False),
                "fallback_providers": data.get("fallback_providers"),
                "default_provider": os.getenv("CHAT_AI_DEFAULT_PROVIDER") or data.get("default_provider", "deepseek")}

    @property
    def providers(self) -> dict[str, dict[str, Any]]:
        return self._state["providers"]

    @property
    def default_provider(self) -> str:
        return self._state["default_provider"]

    def fork(self):
        child = object.__new__(ModelCatalog)
        child.path = self.path
        child._state = self._state
        child._lock = self._lock
        child._bound_target = None
        child._binding = None
        return child

    def model_options(self, provider_name: str, model_name: str) -> dict[str, Any]:
        provider = self.providers.get(provider_name, {})
        discovered = next((item for item in self._state["discovered"].get(provider_name, [])
                           if item["id"] == model_name), {})
        options = {"id": model_name, "name": model_name, **discovered,
                   **provider.get("defaults", {}),
                   **(provider.get("models", {}).get(model_name) or {})}
        for key in ("reasoning_efforts", "default_reasoning_effort"):
            options.pop(key, None)
            if key in discovered:
                options[key] = discovered[key]
        return options

    def allows(self, provider_name: str, model_name: str) -> bool:
        provider = self.providers.get(provider_name)
        return (provider is not None
                and (not self._state["restrict_models"] or model_name in provider.get("models", {}))
                and self.model_options(provider_name, model_name).get("enabled", True) is not False)

    def models_for(self, provider_name: str) -> list[dict[str, Any]]:
        # Only API discoveries are selectable; manual overrides never imply availability.
        return [self.model_options(provider_name, item["id"])
                for item in self._state["discovered"].get(provider_name, [])
                if self.allows(provider_name, item["id"])]

    def reasoning_efforts(self, provider_name: str, model_name: str) -> list[str]:
        if self.providers.get(provider_name, {}).get("adapter", provider_name) not in {"gpt", "deepseek"}:
            return []
        levels = self.model_options(provider_name, model_name).get("reasoning_efforts")
        if not isinstance(levels, list):
            return []
        return list(dict.fromkeys(level for level in levels if isinstance(level, str) and level))

    def resolve(self, provider_name: str, model_name: str | None = None, *,
                reasoning_effort: str | None = None) -> ModelTarget:
        provider = self.providers.get(provider_name)
        if provider is None:
            raise ValueError(f"unknown provider: {provider_name}")
        model_name = model_name or provider.get("default_model")
        if not model_name:
            raise ValueError(f"unknown model: {provider_name}/{model_name}")
        # Keep historical/default identities resolvable even while a service is offline.
        entry = self.model_options(provider_name, model_name)
        if not self.allows(provider_name, model_name):
            raise ValueError(f"model not allowed: {provider_name}/{model_name}")
        levels = self.reasoning_efforts(provider_name, model_name)
        if reasoning_effort is not None and reasoning_effort not in levels:
            raise ValueError(f"unsupported reasoning effort: {provider_name}/{model_name}")
        thinking = entry.get("thinking", "disabled")
        effort = reasoning_effort or (entry.get("default_reasoning_effort") if levels else None) or ""
        if provider_name == "deepseek" and effort:
            thinking = "disabled" if effort == "none" else "enabled"
        return ModelTarget(provider_name, model_name, thinking, effort)

    def default(self) -> ModelTarget:
        return self.resolve(self.default_provider)

    def restore_route(self, model: dict[str, str], *, explicit: bool) -> dict[str, str]:
        if explicit:
            return model
        routes = self.providers.get(model['provider'], {}).get('restore_model_routes', {})
        provider = routes.get(model['name'])
        return {**model, 'provider': provider} if provider else model

    def new_session_default(self) -> ModelTarget:
        """Choose from the latest discovery snapshot, without changing configured defaults."""
        with self._lock:
            available = [(provider, item["id"]) for provider in self.providers
                         for item in self.models_for(provider)]
            configured = (self.default_provider,
                          self.providers.get(self.default_provider, {}).get("default_model"))
            if configured in available:
                return self.resolve(*configured)
            fallbacks = self._state["fallback_providers"]
            if fallbacks is not None:
                for provider in fallbacks:
                    candidate = (provider, self.providers.get(provider, {}).get("default_model"))
                    if candidate in available:
                        return self.resolve(*candidate)
                return self.default()
            local = [item for item in available if item[0].startswith("local-")]
            if local or available:
                return self.resolve(*random.choice(local or available))
            # No available alternative: retain the configured identity; the UI shows an empty list.
            return self.default()

    def supports_vision(self, model: dict[str, str]) -> bool:
        entry = self.model_options(model["provider"], model["name"])
        vision = entry.get("vision")
        if isinstance(vision, bool):
            return vision
        modalities = entry.get("input_modalities")
        return isinstance(modalities, list) and "image" in modalities

    def protocol(self, model: dict[str, str]) -> str:
        entry = self.model_options(model["provider"], model["name"])
        protocol = entry.get("protocol", "chat_completions")
        if protocol not in ("chat_completions", "responses"):
            raise ValueError(f"unknown model protocol: {protocol}")
        return protocol

    def supports_video(self, model: dict[str, str]) -> bool:
        if self.protocol(model) != "responses":
            return False
        entry = self.model_options(model["provider"], model["name"])
        video = entry.get("video")
        if isinstance(video, bool):
            return video
        modalities = entry.get("input_modalities")
        return isinstance(modalities, list) and "video" in modalities

    def get_binding(self, target: ModelTarget) -> tuple[Any, Any]:
        if self._state["restrict_models"] and not self.allows(target.provider, target.name):
            raise ValueError(f"model not allowed: {target.provider}/{target.name}")
        provider = self.providers[target.provider]
        env_name = provider.get("api_key_env")
        api_key = os.getenv(env_name) if env_name else None
        api_key = api_key or provider.get("api_key_default")
        if not api_key and target.provider.startswith("local-"):
            api_key = "local"
        if not api_key:
            raise RuntimeError(f"missing environment variable: {env_name}")
        base_url = os.getenv(provider.get("base_url_env", "")) or provider["base_url"]
        binding_key = (target, base_url, api_key)
        if binding_key == self._bound_target and self._binding is not None:
            return self._binding
        adapter = create_provider(provider.get("adapter", target.provider), target.thinking, model=target.name,
                                  reasoning_effort=target.reasoning_effort)
        binding = (ModelHttpClient(api_key=api_key, base_url=base_url), adapter)
        previous = self._binding
        self._binding, self._bound_target = binding, binding_key
        if previous:
            previous[0].close()
        return binding

    def token_counter(self, model: dict[str, str]) -> str:
        provider = self.providers[model["provider"]]
        entry = self.model_options(model["provider"], model["name"])
        return entry.get("token_counter", provider.get("token_counter", "estimate"))

    def close(self) -> None:
        if self._binding:
            self._binding[0].close()
            self._binding = None
            self._bound_target = None
