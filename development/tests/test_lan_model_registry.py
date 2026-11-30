"""Account-authoritative discovery with local Codex capability metadata."""

import asyncio
import base64
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import test_lan_server as fixture
from codex_lan.model_registry import (
    MAX_MODEL_PAGES, MAX_MODELS, ModelRegistryError, account_model_catalog,
    model_catalog, parse_chatgpt_model_registry, read_model_registry, supports_direct_model_catalog,
)
from codex_lan.runtime import Peer, Runtime
from codex_lan.worker import CodexAppServer, WorkerError


class ModelRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_all_pages_and_preserves_hidden_exclusions_and_provider_capabilities(self):
        first = {"id": "first", "model": "gpt-6.1-sol", "isDefault": True,
                 "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                 "serviceTiers": [{"id": "priority", "name": "Fast"}]}
        second = {"id": "second", "model": "another-provider-model"}
        request = AsyncMock(side_effect=[
            {"data": [first], "nextCursor": "page-two"},
            {"data": [{"id": "hidden", "hidden": True}, second], "nextCursor": None},
        ])
        result = await read_model_registry(request, timeout=4)
        self.assertEqual(result, [first, {"id": "hidden", "hidden": True}, second])
        self.assertIsNot(result[0], first)
        self.assertEqual(request.await_args_list[0].args,
                         ("model/list", {"limit": MAX_MODELS, "includeHidden": True}))
        self.assertEqual(request.await_args_list[1].args[1]["cursor"], "page-two")
        self.assertEqual(request.await_args_list[1].kwargs, {"timeout": 4})

    async def test_malformed_catalog_is_never_partially_accepted(self):
        invalid = (None, [], {}, {"data": None}, {"data": [None]}, {"data": [{}]},
                   {"data": [{"id": 1}]}, {"data": [{"id": ""}]},
                   {"data": [{"id": "x" * 201}]},
                   {"data": [{"id": "same"}, {"id": "same"}]})
        for response in invalid:
            with self.subTest(response=response), self.assertRaises(ModelRegistryError):
                await read_model_registry(AsyncMock(return_value=response))
        request = AsyncMock(side_effect=[{"data": [{"id": "good"}], "nextCursor": "two"},
                                         {"data": [{"id": "good"}]}])
        with self.assertRaises(ModelRegistryError):
            await read_model_registry(request)

    async def test_pagination_is_bounded_including_hidden_entries(self):
        for cursor in ("", False, {}, "x" * 4097):
            with self.subTest(cursor=cursor), self.assertRaises(ModelRegistryError):
                await read_model_registry(AsyncMock(return_value={"data": [], "nextCursor": cursor}))
        request = AsyncMock(return_value={"data": [], "nextCursor": "same"})
        with self.assertRaises(ModelRegistryError):
            await read_model_registry(request)
        self.assertEqual(request.await_count, 2)
        request = AsyncMock(side_effect=[{"data": [], "nextCursor": str(page)}
                                         for page in range(MAX_MODEL_PAGES)])
        with self.assertRaises(ModelRegistryError):
            await read_model_registry(request)
        self.assertEqual(request.await_count, MAX_MODEL_PAGES)
        hidden = [{"id": str(index), "hidden": True} for index in range(MAX_MODELS)]
        request = AsyncMock(side_effect=[{"data": hidden, "nextCursor": "two"},
                                         {"data": [{"id": "overflow"}]}])
        with self.assertRaises(ModelRegistryError):
            await read_model_registry(request)

    def test_chatgpt_catalog_filters_visibility_deduplicates_and_preserves_order(self):
        result = parse_chatgpt_model_registry({"models": [
            {"slug": "second", "display_name": "Second", "visibility": "list", "secret": "drop"},
            {"slug": "hidden", "display_name": "Hidden", "visibility": "hide"},
            {"slug": "first", "display_name": "First", "visibility": "list"},
            {"slug": "second", "display_name": "Duplicate", "visibility": "list"},
        ]})
        self.assertEqual(result, [{"slug": "second", "display_name": "Second"},
                                  {"slug": "first", "display_name": "First"}])

    def test_chatgpt_catalog_rejects_empty_or_malformed_visible_models(self):
        for payload in (None, {}, {"models": None}, {"models": []},
                        {"models": [{"slug": "x", "visibility": "list"}]},
                        {"models": [{"slug": "", "display_name": "X", "visibility": "list"}]}):
            with self.subTest(payload=payload), self.assertRaises(ModelRegistryError):
                parse_chatgpt_model_registry(payload)

    def test_direct_catalog_requires_the_documented_audience_and_scope(self):
        def token(claims):
            payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
            return f"x.{payload}.x"
        self.assertTrue(supports_direct_model_catalog(token({
            "aud": "https://api.openai.com/v1", "scope": "openid chatgpt.tokens.use.direct",
        })))
        self.assertFalse(supports_direct_model_catalog(token({"aud": "other", "scope": "openid"})))
        self.assertFalse(supports_direct_model_catalog("not-a-token"))

    def test_provider_default_alias_efforts_and_order_take_precedence(self):
        provider = [{"id": "preferred", "model": "gpt-6.1-sol", "isDefault": True,
                     "defaultReasoningEffort": "low", "displayName": "Account Sol",
                     "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                     "serviceTiers": [{"id": "priority", "name": "Fast"}]},
                    {"id": "legacy", "model": "gpt-5.5"}]
        before = deepcopy(provider)
        models = account_model_catalog([
            {"slug": "gpt-6.1-sol", "display_name": "ChatGPT Sol"},
            {"slug": "new-account-model", "display_name": "New model"},
        ], provider)
        self.assertEqual([item["id"] for item in models], ["preferred", "new-account-model"])
        self.assertEqual(models[0]["displayName"], "ChatGPT Sol")
        self.assertTrue(models[0]["availabilityVerified"])
        self.assertEqual(models[0]["catalogSource"], "chatgpt")
        self.assertTrue(models[1]["availabilityVerified"])
        self.assertEqual(provider, before)

    def test_provider_catalog_has_no_client_invented_models(self):
        self.assertEqual(model_catalog([]), [])
        models = model_catalog([{"id": "visible"}, {"id": "hidden", "hidden": True}])
        self.assertEqual([item["id"] for item in models], ["visible"])


class RuntimeModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runtime = Runtime(None, None)
        self.peer = Peer("device", SimpleNamespace(closed=False), ready=True,
                         models=deepcopy(fixture.MODELS))
        self.runtime.peers["device"] = self.peer

    async def test_refresh_is_single_flight_and_does_not_restart_or_reselect(self):
        advertised = {"id": "new", "model": "gpt-6.1-sol", "isDefault": False,
                      "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}
        self.peer.call = AsyncMock(return_value={"data": [*self.peer.models, advertised]})
        first, second = await asyncio.gather(self.runtime.refresh_models("device"),
                                             self.runtime.refresh_models("device"))
        self.assertEqual(first, second)
        self.assertEqual(self.peer.call.await_count, 1)
        self.assertEqual(self.peer.call.await_args.args[0], "model/list")
        self.assertGreater(self.peer.model_refresh_after, time.monotonic())
        self.assertEqual(self.runtime.validate_model("device", "", ""), ("astra", "medium"))
        self.assertTrue(next(item for item in first if item["id"] == "new")["availabilityVerified"])
        with self.assertRaises(ValueError):
            self.runtime.validate_model("device", "gpt-6.1-sol", "ultra")
        await self.runtime.refresh_models("device")
        self.assertEqual(self.peer.call.await_count, 1)

    async def test_account_refresh_persists_minimal_catalog_and_clears_token_copy(self):
        class CatalogStore:
            catalog = None
            def get_model_catalog(self):
                return self.catalog
            def save_model_catalog(self, models):
                self.catalog = {"models": models, "fetched_at": 42.0}
                return self.catalog
        access = "-".join(("test", "access", "value"))
        tokens = {"accessToken": access, "chatgptAccountId": "test-account"}
        runtime = Runtime(CatalogStore(), SimpleNamespace(tokens=AsyncMock(return_value=tokens)))
        runtime.peers["device"] = self.peer
        catalog = [{"slug": "astra", "display_name": "Current Astra"},
                   {"slug": "future", "display_name": "Future"}]
        with patch("codex_lan.runtime.supports_direct_model_catalog", return_value=True), \
                patch("codex_lan.runtime.fetch_chatgpt_model_registry", AsyncMock(return_value=catalog)) as fetch:
            result = await runtime.refresh_account_models("device")
        fetch.assert_awaited_once_with(access)
        self.assertEqual(tokens, {})
        self.assertEqual(result["fetched_at"], 42.0)
        self.assertEqual([item["id"] for item in result["models"]], ["astra", "future"])
        self.assertTrue(result["models"][0]["availabilityVerified"])
        self.assertTrue(result["models"][1]["availabilityVerified"])

    async def test_native_codex_session_refreshes_through_live_model_registry(self):
        class CatalogStore:
            catalog = None
            def get_model_catalog(self):
                return self.catalog
            def save_model_catalog(self, models):
                self.catalog = {"models": models, "fetched_at": 9.0}
                return self.catalog
        tokens = {"accessToken": "-".join(("native", "test", "session"))}
        runtime = Runtime(CatalogStore(), SimpleNamespace(tokens=AsyncMock(return_value=tokens)))
        peer = Peer("device", SimpleNamespace(closed=False), ready=True, models=[])
        peer.call = AsyncMock(return_value={"data": [
            {"id": "alias", "model": "current", "displayName": "Current", "isDefault": True},
            {"id": "hidden", "hidden": True},
        ]})
        runtime.peers["device"] = peer
        result = await runtime.refresh_account_models("device")
        self.assertEqual(tokens, {})
        self.assertEqual(result["models"][0]["model"], "current")
        self.assertEqual(runtime.store.catalog["models"],
                         [{"slug": "current", "display_name": "Current"}])
        peer.call.assert_awaited_once()

    async def test_failed_refresh_preserves_previous_catalog_without_logging_provider_detail(self):
        previous = deepcopy(self.peer.models)
        for failure in (ConnectionError("secret-provider-detail"), RuntimeError("secret-provider-detail")):
            self.peer.model_refresh_after = 0
            self.peer.call = AsyncMock(side_effect=failure)
            with self.assertLogs("codex_lan.runtime", level="INFO") as messages:
                result = await self.runtime.refresh_models("device")
            self.assertEqual(self.peer.models, previous)
            self.assertEqual(result[0]["id"], "astra")
            self.assertNotIn("secret-provider-detail", str(messages.output))
            self.assertGreater(self.peer.model_refresh_after, time.monotonic())
        self.peer.model_refresh_after = 0
        self.peer.call = AsyncMock(return_value={"data": [{"id": "new"}], "nextCursor": "same"})
        await self.runtime.refresh_models("device")
        self.assertEqual(self.peer.models, previous)

    async def test_refresh_timeout_is_bounded_and_keeps_existing_models(self):
        async def stalled(*args, **kwargs):
            await asyncio.Event().wait()
        self.peer.call = AsyncMock(side_effect=stalled)
        with patch("codex_lan.runtime.MODEL_REFRESH_TIMEOUT_SECONDS", 0.01):
            result = await self.runtime.refresh_models("device")
        self.assertEqual(result[0]["id"], "astra")
        self.assertEqual(self.peer.models, fixture.MODELS)

    async def test_replaced_peer_cannot_receive_previous_connections_catalog(self):
        replacement = Peer("device", SimpleNamespace(closed=False), ready=True,
                           models=[{"id": "replacement"}])
        async def replacing(*args, **kwargs):
            self.runtime.peers["device"] = replacement
            return {"data": [{"id": "stale"}]}
        self.peer.call = AsyncMock(side_effect=replacing)
        result = await self.runtime.refresh_models("device")
        self.assertEqual(result[0]["id"], "replacement")
        self.assertEqual(replacement.models, [{"id": "replacement"}])

    async def test_offline_never_advertises_manual_fallbacks(self):
        self.peer.ready = False
        self.assertEqual(await self.runtime.refresh_models("device"), [])
        self.assertEqual(self.runtime.models("device"), [])
        self.assertEqual(await self.runtime.refresh_models("missing"), [])
        with self.assertRaisesRegex(ValueError, "catalog"):
            self.runtime.validate_model("device", "gpt-6.1-sol", "high")

    def test_only_provider_or_persisted_models_can_be_selected(self):
        self.assertEqual(self.runtime.validate_model("device", "astra", "medium"),
                         ("astra", "medium"))
        with self.assertRaises(ValueError):
            self.runtime.validate_model("device", "client-invented-model", "low")
        self.peer.models = []
        self.assertEqual(self.runtime.models("device"), [])
        with self.assertRaises(ValueError):
            self.runtime.validate_model("device", "", "")
        with self.assertRaises(ValueError):
            self.runtime.validate_model("device", "gpt-6-sol", "low")


class WorkerModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_discovery_has_one_total_timeout_across_pages(self):
        pages = []
        async def request(method, params, **kwargs):
            if method == "model/list":
                pages.append(params)
                if len(pages) == 1:
                    return {"data": [{"id": "first"}], "nextCursor": "two"}
                await asyncio.Event().wait()
            return {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = CodexAppServer(root / "unused-codex", root, root, AsyncMock(), AsyncMock())
            app.request = request
            app.notify = AsyncMock()
            with patch("codex_lan.worker.MODEL_DISCOVERY_TIMEOUT_SECONDS", 0.01):
                with self.assertRaisesRegex(WorkerError, "model registry discovery timed out"):
                    await app.initialize({"accessToken": "fake-token", "chatgptAccountId": "fake-account"})
        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[1]["cursor"], "two")


class ModelApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.LanServerTests.asyncSetUp
    asyncTearDown = fixture.LanServerTests.asyncTearDown
    request = fixture.LanServerTests.request
    until = fixture.LanServerTests.until
    worker = fixture.LanServerTests.worker
    room = fixture.LanServerTests.room
    submit_run = fixture.LanServerTests.submit_run
    ready_run = fixture.LanServerTests.ready_run

    async def test_refresh_endpoint_returns_runtime_catalog(self):
        expected = {"models": [{"id": "account-model"}], "fetched_at": 42.0}
        self.service.runtime.refresh_account_models = AsyncMock(return_value=expected)
        result = await self.request("POST", "/api/models/refresh", self.a, json={})
        self.assertEqual(result, expected)
        self.service.runtime.refresh_account_models.assert_awaited_once_with(self.a["device"]["id"])


if __name__ == "__main__":
    unittest.main()
