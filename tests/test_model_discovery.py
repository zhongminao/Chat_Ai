import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from agent.model.catalog import ModelCatalog
from agent.model.discovery import refresh_catalog
from agent.web import app as web


class ModelDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "providers.yaml"
        self.config = {"default_provider": "gpt", "providers": {
            "gpt": {"base_url": "http://gpt/v1", "api_key_default": "key",
                    "default_model": "sol", "defaults": {"default_reasoning_effort": "medium"},
                    "models": {"sol": {"default_reasoning_effort": "high"}}},
            "deepseek": {"base_url": "http://deepseek/v1", "default_model": "flash"}}}
        self.save()
        self.catalog = ModelCatalog(self.path)

    def save(self):
        self.path.write_text(yaml.safe_dump(self.config, sort_keys=False))

    def response(self, url, key, timeout):
        if "gpt" in url:
            return {"data": [{"id": "sol", "reasoning_efforts": ["medium", "xhigh"],
                              "default_reasoning_effort": "xhigh"},
                             {"id": "image", "supported_endpoint_types": ["image-generation", "openai"]}]}
        return {"data": [{"id": "flash", "effort": {"supported_levels": ["low", "high"], "default_level": "low"},
                          "input_modalities": ["text", "image"]}]}

    def test_discovery_merges_policy_without_writing_config_or_using_overrides_as_directory(self):
        before = self.path.read_bytes()
        self.assertEqual(self.catalog.models_for("gpt"), [])
        with patch("agent.model.discovery.get_json", side_effect=self.response) as fetch:
            self.assertEqual(refresh_catalog(self.catalog), {"gpt": "ok", "deepseek": "ok"})
        self.assertCountEqual([c.args[0] for c in fetch.call_args_list],
                              ["http://gpt/v1/models", "http://deepseek/v1/models"])
        self.assertEqual([m["id"] for m in self.catalog.models_for("gpt")], ["sol"])
        self.assertEqual(self.catalog.resolve("gpt").reasoning_effort, "xhigh")
        self.assertEqual(self.catalog.reasoning_efforts("deepseek", "flash"), [])
        self.assertEqual(self.catalog.resolve("deepseek").reasoning_effort, "")
        self.assertTrue(self.catalog.supports_vision({"provider": "deepseek", "name": "flash"}))
        self.assertEqual(self.path.read_bytes(), before)

    def test_offline_empty_and_recovery_preserve_config_and_hide_empty_groups(self):
        before = self.path.read_bytes()
        with patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)):
            with patch("agent.model.discovery.get_json", side_effect=self.response):
                self.assertEqual(len(web.models()["models"]), 2)
            with patch("agent.model.discovery.get_json", side_effect=OSError("offline")):
                result = web.models()
                self.assertEqual(result["models"], [])
                self.assertEqual(result["defaultModel"]["provider"], "gpt")
                self.assertEqual(result["defaultModel"]["name"], "sol")
            self.assertEqual(self.catalog.resolve("gpt").name, "sol")
            with patch("agent.model.discovery.get_json", return_value={"data": []}):
                result = web.models()
                self.assertEqual(result["models"], [])
                self.assertEqual(result["defaultModel"]["provider"], "gpt")
                self.assertEqual(result["defaultModel"]["name"], "sol")
            with patch("agent.model.discovery.get_json", side_effect=self.response):
                self.assertEqual(len(web.models()["models"]), 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_user_refresh_rereads_added_removed_providers_and_defaults_shared_with_forks(self):
        child = self.catalog.fork()
        self.config["providers"].pop("deepseek")
        self.config["providers"]["local-new"] = {
            "base_url": "http://new/v1", "default_model": "new",
            "defaults": {"vision": True, "thinking": "enabled"}}
        self.config["default_provider"] = "local-new"
        self.save()
        before = self.path.read_bytes()
        with patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)), \
             patch("agent.model.discovery.get_json", return_value={"data": [{"id": "new", "supported_endpoint_types": ["openai"]}]}):
            groups = web.models()["models"]
        self.assertEqual([g["provider"] for g in groups], ["gpt", "local-new"])
        self.assertNotIn("deepseek", child.providers)
        self.assertEqual(child.default().thinking, "enabled")
        self.assertTrue(child.supports_vision(child.default().as_dict()))
        self.assertEqual(self.path.read_bytes(), before)

    def test_previous_snapshot_remains_visible_until_all_queries_finish(self):
        with patch("agent.model.discovery.get_json", side_effect=self.response):
            refresh_catalog(self.catalog)
        def response(url, key, timeout):
            self.assertEqual(self.catalog.models_for("gpt")[0]["id"], "sol")
            return {"data": []}
        with patch("agent.model.discovery.get_json", side_effect=response):
            refresh_catalog(self.catalog)
        self.assertEqual(self.catalog.models_for("gpt"), [])

    def test_discovery_alone_controls_efforts_and_manual_vision_still_wins(self):
        self.config["providers"]["deepseek"]["defaults"] = {
            "reasoning_efforts": ["none", "high"], "default_reasoning_effort": "high", "vision": False}
        self.config["providers"]["deepseek"]["models"] = {
            "flash": {"reasoning_efforts": ["none", "max"], "default_reasoning_effort": "max", "vision": True},
            "hidden": {"enabled": False}, "not-loaded": {"vision": True}}
        self.save()
        with patch("agent.model.discovery.get_json", return_value={"data": [
            {"id": "flash", "reasoning_efforts": ["none", " low ", "low", "", None],
             "default_reasoning_effort": "low"}, {"id": "hidden"}]}):
            refresh_catalog(self.catalog)
        self.assertEqual([m["id"] for m in self.catalog.models_for("deepseek")], ["flash"])
        self.assertEqual(self.catalog.reasoning_efforts("deepseek", "flash"), ["none", "low"])
        self.assertEqual(self.catalog.resolve("deepseek").reasoning_effort, "low")
        self.assertEqual(self.catalog.resolve("deepseek").thinking, "enabled")
        with self.assertRaises(ValueError):
            self.catalog.resolve("deepseek", "flash", reasoning_effort="max")
        self.assertTrue(self.catalog.supports_vision({"provider": "deepseek", "name": "flash"}))

    def test_invalid_default_is_not_used_and_refresh_replaces_effort_metadata(self):
        with patch("agent.model.discovery.get_json", side_effect=self.response):
            refresh_catalog(self.catalog)
        self.assertEqual(self.catalog.resolve("gpt").reasoning_effort, "xhigh")
        with patch("agent.model.discovery.get_json", return_value={"data": [
            {"id": "sol", "reasoning_efforts": ["low"], "default_reasoning_effort": "xhigh"},
        ]}):
            refresh_catalog(self.catalog)
        self.assertEqual(self.catalog.reasoning_efforts("gpt", "sol"), ["low"])
        self.assertNotIn("default_reasoning_effort", self.catalog.model_options("gpt", "sol"))
        self.assertEqual(self.catalog.resolve("gpt").reasoning_effort, "")

    def test_vision_discovery_and_api_use_the_same_effective_capability(self):
        self.config["providers"]["gpt"]["models"]["sol"]["vision"] = True
        self.config["providers"]["gpt"]["models"]["force-off"] = {"vision": False}
        self.config["providers"]["local-test"] = {"base_url": "http://local/v1", "default_model": "local"}
        self.save()
        responses = {
            "http://gpt/v1/models": {"data": [
                {"id": "sol", "supported_endpoint_types": ["openai"]},
                {"id": "with-vision", "input_modalities": ["text", " Image ", "image", 1]},
                {"id": "force-off", "input_modalities": ["image"]},
                {"id": "no-vision", "vision": False, "input_modalities": ["image"]},
                {"id": "unknown", "vision": "true", "input_modalities": None, "output_modalities": ["image"]},
                {"id": "image-gen", "supported_endpoint_types": ["image-generation", "openai"]},
                {"input_modalities": ["image"]},
            ]},
            "http://deepseek/v1/models": {"data": [
                {"id": "flash", "input_modalities": ["text", "image"]},
                {"id": "pro", "input_modalities": ["text"]},
            ]},
            "http://local/v1/models": {"data": [{"id": "local", "vision": True}]},
        }
        with patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)), \
             patch("agent.model.discovery.get_json", side_effect=lambda url, *_: responses[url]) as fetch:
            groups = web.models()["models"]
        self.assertCountEqual([c.args[0] for c in fetch.call_args_list], list(responses))
        self.assertTrue(all(c.args[2] == 5 for c in fetch.call_args_list))
        expected = {
            "gpt": {"sol": True, "with-vision": True, "force-off": False, "no-vision": False, "unknown": False},
            "deepseek": {"flash": True, "pro": False},
            "local-test": {"local": True},
        }
        self.assertEqual({group["provider"]: {item["id"]: item["vision"] for item in group["models"]}
                          for group in groups}, expected)
        for provider, models in expected.items():
            for model, vision in models.items():
                self.assertEqual(self.catalog.supports_vision({"provider": provider, "name": model}), vision)
        options = self.catalog.model_options("gpt", "with-vision")
        self.assertEqual(options["input_modalities"], ["text", "image"])
        self.assertNotIn("input_modalities", self.catalog.model_options("gpt", "unknown"))

    def test_video_is_per_model_and_requires_a_compatible_protocol(self):
        self.config["providers"]["gpt"]["models"].update({
            "future-native": {"protocol": "responses", "video": True},
            "discover-native": {"protocol": "responses"},
            "disable-native": {"protocol": "responses", "video": False},
            "responses-text": {"protocol": "responses"},
            "chat-metadata-only": {},
        })
        self.save()
        raw = {"data": [{"id": "future-native", "supported_endpoint_types": ["openai-response"]},
                        {"id": "unconfigured-responses-only", "supported_endpoint_types": ["openai-response"]},
                        {"id": "discover-native", "input_modalities": [" Video "]},
                        {"id": "disable-native", "video": True},
                        {"id": "responses-text"},
                        {"id": "chat-metadata-only", "video": True}]}
        with patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)), \
             patch("agent.model.discovery.get_json", return_value=raw):
            models = next(g["models"] for g in web.models()["models"] if g["provider"] == "gpt")
        self.assertNotIn("unconfigured-responses-only", {row["id"] for row in models})
        self.assertEqual({row["id"] for row in models if row.get("video")},
                         {"future-native", "discover-native"})
        self.assertEqual(self.catalog.protocol({"provider": "gpt", "name": "responses-text"}), "responses")
        self.assertEqual(self.catalog.protocol({"provider": "gpt", "name": "chat-metadata-only"}), "chat_completions")

    def test_split_gpt_groups_keep_same_id_separate_if_dedicated_discovery_fails(self):
        source = Path(__file__).resolve().parents[1] / "agent/model/providers/providers.yaml"
        providers = yaml.safe_load(source.read_text())["providers"]
        self.config["providers"] = {name: providers[name] for name in ("gpt", "gpt-res")}
        self.save()
        model = "gpt-6.3-astra"
        down = False

        def response(url, key, timeout):
            dedicated = url.endswith("/gpt-res/v1/models")
            if dedicated and down:
                raise OSError("dedicated unavailable")
            self.assertIn(url, ("http://test.invalid/gpt-chat/v1/models", "http://test.invalid/gpt-res/v1/models"))
            self.assertEqual(key, "res-client" if dedicated else "chat-client")
            return {"data": [{"id": model, "dedicated_route": dedicated, "video": True,
                              "reasoning_efforts": ["low", "medium"], "default_reasoning_effort": "medium"}]}

        with patch.dict("os.environ", {"CHAT_AI_GPT_BASE_URL": "http://test.invalid/gpt-chat/v1",
                                      "CHAT_AI_GPT_RES_BASE_URL": "http://test.invalid/gpt-res/v1",
                                      "CHAT_AI_GPT_API_KEY": "chat-client", "CHAT_AI_GPT_RES_API_KEY": "res-client"}), \
             patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)), \
             patch("agent.model.discovery.get_json", side_effect=response):
            groups = web.models()["models"]
            self.assertEqual([(g["provider"], [m["id"] for m in g["models"]]) for g in groups],
                             [("gpt", [model]), ("gpt-res", [model])])
            for group, dedicated in zip(groups, (False, True), strict=True):
                entry, = group["models"]
                self.assertTrue(entry["vision"])
                self.assertIs(entry.get("video", False), dedicated)
                self.assertIs(entry.get("dedicated_route", False), dedicated)
                self.assertEqual(self.catalog.resolve(group["provider"], model, reasoning_effort="low").reasoning_effort, "low")
            down = True
            self.assertEqual(web.models()["models"], groups[:1])

    def test_model_api_passes_dedicated_route_flag_without_renaming_model(self):
        raw = {"data": [{"id": "sol", "dedicated_route": True}, {"id": "ordinary", "dedicated_route": "yes"}]}
        with patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)), \
             patch("agent.model.discovery.get_json", return_value=raw):
            models = next(g["models"] for g in web.models()["models"] if g["provider"] == "gpt")
        self.assertEqual([(row["id"], row["name"], row.get("dedicated_route")) for row in models],
                         [("sol", "sol", True), ("ordinary", "ordinary", None)])

    def test_web_startup_queries_without_changing_provider_file(self):
        import asyncio
        before = self.path.read_bytes()
        async def startup():
            async with web.lifespan(web.app):
                await asyncio.sleep(0.05)
        with patch.object(web, "registry", SimpleNamespace(catalog=self.catalog)), \
             patch("agent.model.discovery.get_json", side_effect=self.response) as fetch:
            asyncio.run(startup())
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_queries_run_concurrently(self):
        from threading import Barrier
        barrier = Barrier(2, timeout=2)
        def response(url, key, timeout):
            barrier.wait()
            return {"data": []}
        with patch("agent.model.discovery.get_json", side_effect=response):
            self.assertEqual(refresh_catalog(self.catalog), {"gpt": "ok", "deepseek": "ok"})
