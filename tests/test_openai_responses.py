from __future__ import annotations

from dataclasses import replace
import importlib
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
import httpx
from openai import AsyncOpenAI

from src.plugins.ai_chat.llm_gateway import (
    AnthropicMessagesProvider,
    LLMConfigError,
    LLMConnectionError,
    LLMGateway,
    LLMOutcomeUnknownError,
    LLMProviderError,
    LLMRateLimitError,
    OpenAIResponsesProvider,
    _profile_supports_request,
    _request_for_profile,
    _responses_request,
    _responses_response,
)
from src.plugins.ai_chat.model_budget import ModelCallBudget, model_budget_scope
from src.plugins.ai_chat.model_catalog import ModelCapabilities, ModelCatalog, ModelProfile

agent = importlib.import_module("src.plugins.ai_chat.agent_loop")
TOOL = {"type": "function", "function": {
    "name": "get_current_time", "description": "TEST read time",
    "parameters": {"type": "object", "properties": {}},
}}
CALL = {"type": "function_call", "id": "TEST_ITEM", "call_id": "TEST_CALL",
        "name": "get_current_time", "arguments": "{}", "status": "completed"}


def profile(**changes):
    return replace(ModelProfile(
        name="test-responses", provider="test", protocol="openai-responses",
        model="TEST_MODEL", base_url="https://example.test/v1", api_key="TEST_KEY",
        capabilities=ModelCapabilities.defaults_for("openai-responses"),
    ), **changes)


def payload(output=None, **changes):
    return {
        "id": "TEST_RESPONSE", "object": "response", "created_at": 0,
        "model": "TEST_MODEL", "status": "completed", "error": None,
        "incomplete_details": None, "parallel_tool_calls": True,
        "tool_choice": "auto", "tools": [],
        "output": output if output is not None else [{
            "type": "message", "id": "TEST_MESSAGE", "role": "assistant",
            "status": "completed", "content": [
                {"type": "output_text", "text": "TEST answer", "annotations": []},
            ],
        }],
        "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18,
                  "input_tokens_details": {"cached_tokens": 3},
                  "output_tokens_details": {"reasoning_tokens": 2}},
        **changes,
    }


class ResponsesConversionTests(unittest.TestCase):
    def test_catalog_defaults_and_overrides(self):
        catalog = ModelCatalog.from_json(json.dumps({"test": {
            "protocol": "openai-responses", "model": "TEST_MODEL", "api_key": "TEST_KEY",
        }}), default_profile="test", environ={})
        selected = catalog.default
        self.assertEqual(selected.protocol, "openai-responses")
        self.assertTrue(selected.capabilities.tools)
        self.assertTrue(selected.capabilities.json_mode)
        self.assertFalse(selected.capabilities.streaming)
        self.assertFalse(selected.capabilities.model_listing)
        self.assertFalse(selected.capabilities.vision)
        self.assertFalse(selected.capabilities.video)
        self.assertEqual(selected.max_output_tokens, 0)
        self.assertTrue(ModelCapabilities.from_mapping("openai-responses", {"vision": True}).vision)

    def test_text_images_and_system_order(self):
        messages = [
            {"role": "system", "content": "TEST rules"},
            {"role": "developer", "content": "TEST instruction"},
            {"role": "user", "content": "TEST question"},
            {"role": "assistant", "content": [{"type": "text", "text": "TEST reply"}]},
            {"role": "system", "content": "TEST later note"},
            {"role": "user", "content": [
                {"type": "text", "text": "TEST picture"},
                {"type": "image_url", "image_url": {"url": "https://example.test/TEST.png", "detail": "low"}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,TEST"}},
            ]},
        ]
        request = _responses_request(profile(), {"messages": messages})
        self.assertEqual(request["input"][:3], messages[:3])
        self.assertEqual(request["input"][3], {"role": "assistant", "content": [
            {"type": "output_text", "text": "TEST reply"},
        ]})
        self.assertEqual(request["input"][4], messages[4])
        self.assertEqual(request["input"][5]["content"], [
            {"type": "input_text", "text": "TEST picture"},
            {"type": "input_image", "image_url": "https://example.test/TEST.png", "detail": "low"},
            {"type": "input_image", "image_url": "data:image/png;base64,TEST", "detail": "auto"},
        ])
        self.assertFalse(request["store"])
        self.assertNotIn("previous_response_id", request)
        self.assertEqual(messages[3]["content"][0]["type"], "text")

    def test_tool_round_trip_uses_call_id_not_item_id(self):
        response = _responses_response(payload([
            {"type": "reasoning", "id": "TEST_REASONING", "summary": []}, CALL,
        ]))
        choice = response.choices[0]
        self.assertEqual(choice.finish_reason, "tool_calls")
        self.assertEqual(choice.message.content, "")
        call = choice.message.tool_calls[0]
        self.assertEqual((call.id, call.type, call.function.name, call.function.arguments),
                         ("TEST_CALL", "function", "get_current_time", "{}"))
        request = _responses_request(profile(), {"messages": [
            agent._assistant_tool_message(choice.message),
            {"role": "tool", "tool_call_id": call.id, "content": "TEST_TIME"},
        ]})
        self.assertEqual(request["input"], [
            {key: CALL[key] for key in ("type", "call_id", "name", "arguments")},
            {"type": "function_call_output", "call_id": "TEST_CALL", "output": "TEST_TIME"},
        ])

    def test_tools_choices_reasoning_json_and_limits(self):
        selected = profile(reasoning_effort="high", thinking="enabled", max_output_tokens=256)
        for choice in ("auto", "none", "required", {"type": "function", "function": {"name": "get_current_time"}}):
            with self.subTest(choice=choice):
                request = _responses_request(selected, _request_for_profile(selected, {
                    "messages": [], "tools": [TOOL], "tool_choice": choice,
                    "max_tokens": 128, "extra_body": {"enable_thinking": True},
                    "reasoning_effort": "low", "response_format": {"type": "json_object"},
                }))
                self.assertEqual(request, {
                    "model": "TEST_MODEL", "input": [], "store": False,
                    "max_output_tokens": 128, "reasoning": {"effort": "high"},
                    "tools": [{"type": "function", **TOOL["function"], "strict": False}],
                    "tool_choice": {"type": "function", "name": "get_current_time"} if isinstance(choice, dict) else choice,
                    "text": {"format": {"type": "json_object"}},
                })
        schema = {"name": "TEST_SCHEMA", "schema": {"type": "object"}, "strict": True}
        self.assertEqual(_responses_request(selected, {
            "messages": [], "response_format": {"type": "json_schema", "json_schema": schema},
        })["text"], {"format": {"type": "json_schema", **schema}})
        strict_tool = {**TOOL, "function": {**TOOL["function"], "strict": True}}
        self.assertTrue(_responses_request(selected, {"messages": [], "tools": [strict_tool]})["tools"][0]["strict"])
        self.assertEqual(_responses_request(selected, {"messages": [], "max_completion_tokens": 512,
                                                       "temperature": 0.2})["max_output_tokens"], 256)
        self.assertEqual(_responses_request(profile(), {"messages": [], "temperature": 0.2})["temperature"], 0.2)
        self.assertNotIn("reasoning", _responses_request(profile(), {"messages": []}))
        no_forcing = replace(selected, capabilities=replace(selected.capabilities, forced_tool_choice=False))
        self.assertEqual(_request_for_profile(no_forcing, {"tools": [TOOL], "tool_choice": "required"})["tool_choice"], "auto")

    def test_text_finish_reasons_and_usage(self):
        for incomplete, finish in ((None, "stop"), ({"reason": "max_output_tokens"}, "length"),
                                   ({"reason": "content_filter"}, "stop")):
            with self.subTest(incomplete=incomplete):
                response = _responses_response(payload(
                    incomplete_details=incomplete, status="incomplete" if incomplete else "completed"))
                self.assertEqual(response.choices[0].message.content, "TEST answer")
                self.assertEqual(response.choices[0].message.tool_calls, [])
                self.assertEqual(response.choices[0].finish_reason, finish)
                self.assertEqual((response.usage.prompt_tokens, response.usage.completion_tokens,
                                  response.usage.total_tokens), (11, 7, 18))
                self.assertEqual(response.usage.prompt_tokens_details, {"cached_tokens": 3})
                self.assertEqual(response.usage.completion_tokens_details, {"reasoning_tokens": 2})
        self.assertIsNone(_responses_response(payload(usage=None)).usage)

    def test_budget_stays_in_chat_shape_until_conversion_and_video_is_rejected(self):
        selected = profile(max_output_tokens=256)
        prepared, reservation = ModelCallBudget(10000).prepare(
            selected, {"messages": [], "max_completion_tokens": 128})
        self.assertEqual(prepared["max_tokens"], 128)
        self.assertNotIn("max_completion_tokens", prepared)
        self.assertEqual(_responses_request(selected, prepared)["max_output_tokens"], 128)
        reservation.finish(_responses_response(payload()).usage)
        self.assertEqual(reservation.budget.charged_tokens, 18)
        self.assertFalse(_profile_supports_request(
            replace(selected, capabilities=replace(selected.capabilities, video=True)),
            {"messages": [{"role": "user", "content": [{"type": "video_url"}]}]},
        ))


class ResponsesProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_and_model_listing_are_refused(self):
        for provider in (AnthropicMessagesProvider(), OpenAIResponsesProvider()):
            self.addAsyncCleanup(provider.close)
            with self.subTest(provider=type(provider).__name__):
                with self.assertRaisesRegex(LLMConfigError, "does not enable streaming"):
                    await provider.create_completion(profile(), messages=[], stream=True)
                with self.assertRaisesRegex(LLMConfigError, "model listing is not enabled"):
                    await provider.list_models(profile())
        gateway = LLMGateway()
        self.addAsyncCleanup(gateway.close)
        with self.assertRaisesRegex(LLMConfigError, "does not support streaming"):
            await gateway.create_completion(profile(), messages=[], stream=True)
        with self.assertRaisesRegex(LLMConfigError, "model listing is not enabled"):
            await gateway.list_models(profile())

    async def test_clients_cache_endpoint_key_timeout_and_close(self):
        provider = OpenAIResponsesProvider()
        self.addAsyncCleanup(provider.close)
        clients = [Mock(close=AsyncMock()) for _ in range(4)]
        first = profile(timeout_seconds=12)
        with patch("src.plugins.ai_chat.llm_gateway.AsyncOpenAI", side_effect=clients) as constructor:
            self.assertIs(provider._client(first), clients[0])
            self.assertIs(provider._client(replace(first, model="TEST_OTHER_MODEL")), clients[0])
            for index, changed in enumerate((replace(first, api_key="TEST_OTHER_KEY"),
                                              replace(first, base_url="https://other.test/v1"),
                                              replace(first, timeout_seconds=30)), 1):
                self.assertIs(provider._client(changed), clients[index])
        self.assertEqual(constructor.call_args_list[0].kwargs,
                         {"api_key": "TEST_KEY", "base_url": first.base_url, "timeout": 12})
        await provider.close()
        for client in clients:
            client.close.assert_awaited_once()

    async def test_sdk_errors_use_existing_mapping_without_sdk_retries(self):
        for error, expected in ((429, LLMRateLimitError), (401, LLMProviderError),
                                (400, LLMProviderError), (httpx.ConnectError("TEST_CONNECT"), LLMConnectionError),
                                (httpx.ReadTimeout("TEST_TIMEOUT"), LLMOutcomeUnknownError)):
            with self.subTest(error=error):
                seen = []

                def transport(request):
                    seen.append(request)
                    if isinstance(error, Exception):
                        raise error
                    return httpx.Response(error, json={"error": {"message": "TEST_ERROR"}})

                client = AsyncOpenAI(api_key="TEST_KEY", base_url=profile().base_url,
                                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
                provider = OpenAIResponsesProvider()
                provider._clients[profile().client_cache_key] = client
                self.addAsyncCleanup(provider.close)
                with self.assertRaises(expected) as caught:
                    await provider.create_completion(profile(), messages=[])
                self.assertEqual(len(seen), 1)
                if isinstance(caught.exception, LLMProviderError):
                    self.assertEqual(caught.exception.status_code, error)

    async def test_agent_turn_over_local_responses_http_with_tool_and_no_streaming(self):
        requests = []

        async def respond(request):
            requests.append((request.path, request.headers, await request.json()))
            return web.json_response(payload([CALL]) if len(requests) == 1 else payload())

        app = web.Application()
        app.router.add_post("/v1/responses", respond)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        selected = profile(base_url=str(server.make_url("/v1")), max_output_tokens=256, reasoning_effort="high")
        catalog = ModelCatalog({selected.name: selected}, default_profile=selected.name)
        gateway = LLMGateway(catalog=catalog)
        self.addAsyncCleanup(gateway.close)
        execute = AsyncMock(return_value="TEST_TIME")
        sink, trace = AsyncMock(), agent.AgentTrace()
        budget = ModelCallBudget(100000)
        with (patch.object(agent, "_runtime", return_value=(catalog, gateway)),
              patch.object(agent, "settings", replace(agent.settings, stream_enabled=True)),
              model_budget_scope(budget)):
            answer = await agent.ask_deepseek_with_tools(
                "TEST time?", [TOOL], execute, system_prompt="TEST system", profile=selected,
                trace=trace, final_text_sink=sink,
            )
        self.assertEqual(answer, "TEST answer")
        sink.assert_not_awaited()
        execute.assert_awaited_once_with("get_current_time", {})
        self.assertEqual(len(requests), 2)
        for path, headers, body in requests:
            self.assertEqual(path, "/v1/responses")
            self.assertEqual(headers["Authorization"], "Bearer TEST_KEY")
            self.assertFalse(body["store"])
            self.assertNotIn("stream", body)
            self.assertNotIn("extra_body", body)
            self.assertNotIn("reasoning_effort", body)
            self.assertEqual(body["reasoning"], {"effort": "high"})
            self.assertEqual(body["max_output_tokens"], 256)
        replay = requests[1][2]["input"]
        self.assertEqual(replay[-2]["call_id"], "TEST_CALL")
        self.assertEqual(replay[-1]["type"], "function_call_output")
        self.assertEqual(replay[-1]["call_id"], "TEST_CALL")
        self.assertIn("TEST_TIME", replay[-1]["output"])
        self.assertEqual((trace.input_tokens, trace.output_tokens, trace.cached_tokens, trace.total_tokens),
                         (22, 14, 6, 36))
        self.assertEqual(budget.summary()["requests"], 2)
        self.assertEqual(budget.charged_tokens, 36)
        self.assertTrue(budget.summary()["usage_known"])
        self.assertEqual(gateway.health_snapshot()[selected.name]["total_successes"], 2)
