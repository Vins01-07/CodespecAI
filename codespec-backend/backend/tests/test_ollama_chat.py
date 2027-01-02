import asyncio
import httpx
import pytest

from app.config import Settings, settings
from app.core.llm.ollama import (
    OllamaChatProvider,
    OllamaIncompleteGeneration,
    OllamaModelUnavailable,
    OllamaResponseError,
    OllamaTimeout,
    OllamaUnavailable,
)


def make_provider(handler):
    return OllamaChatProvider(
        base_url="http://ollama.test",
        model="qwen3.5:4b",
        timeout=1,
        temperature=0.2,
        num_ctx=4096,
        num_predict=2048,
        max_concurrency=1,
        transport=httpx.MockTransport(handler),
    )


def test_ollama_successful_chat_response():
    def handler(request):
        payload = request.content
        assert b'"model":"qwen3.5:4b"' in payload
        assert b'"think":false' in payload
        assert b'"num_ctx":4096' in payload
        assert b'"num_predict":2048' in payload
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "Grounded answer"}},
        )

    provider = make_provider(handler)
    result = asyncio.run(provider.generate("system", "user"))
    assert result == "Grounded answer"


def test_ollama_normal_completion_metadata_and_thinking_are_not_exposed():
    provider = make_provider(
        lambda request: httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": "Grounded answer",
                    "thinking": "private reasoning",
                },
                "done": True,
                "done_reason": "stop",
                "eval_count": 42,
            },
        )
    )

    result = asyncio.run(provider.generate_result("system", "user"))

    assert result.answer == "Grounded answer"
    assert result.complete is True
    assert result.completion_reason == "stop"
    assert result.eval_count == 42
    assert "private reasoning" not in result.answer


def test_ollama_token_limit_is_reported_as_incomplete():
    provider = make_provider(
        lambda request: httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "Partial answer"},
                "done": True,
                "done_reason": "length",
                "prompt_eval_count": 3410,
                "eval_count": 686,
            },
        )
    )

    result = asyncio.run(provider.generate_result("system", "user"))
    assert result.answer == "Partial answer"
    assert result.complete is False
    assert result.completion_reason == "length"
    assert result.prompt_eval_count == 3410
    assert result.eval_count == 686
    with pytest.raises(OllamaIncompleteGeneration):
        asyncio.run(provider.generate("system", "user"))


@pytest.mark.parametrize(
    "payload_meta,expected_reason",
    [
        ({"done": False}, "incomplete"),
        ({"done": True, "done_reason": "max_tokens"}, "max_tokens"),
    ],
)
def test_ollama_detects_other_incomplete_reasons(payload_meta, expected_reason):
    provider = make_provider(
        lambda request: httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "Partial"},
                "prompt_eval_count": True,
                **payload_meta,
            },
        )
    )

    result = asyncio.run(provider.generate_result("system", "user"))
    assert result.complete is False
    assert result.completion_reason == expected_reason
    assert result.prompt_eval_count is None


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"done_reason": [], "eval_count": "not-a-count", "done": "yes"},
    ],
)
def test_ollama_missing_or_malformed_completion_metadata_is_optional(metadata):
    provider = make_provider(
        lambda request: httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "Answer"},
                **metadata,
            },
        )
    )

    result = asyncio.run(provider.generate_result("system", "user"))

    assert result.answer == "Answer"
    assert result.complete is None
    assert result.completion_reason is None
    assert result.eval_count is None


def test_ollama_model_unavailable():
    provider = make_provider(lambda request: httpx.Response(404, json={"error": "model not found"}))
    with pytest.raises(OllamaModelUnavailable):
        asyncio.run(provider.generate("system", "user"))


def test_ollama_timeout():
    def handler(request):
        raise httpx.TimeoutException("timeout")

    provider = make_provider(handler)
    with pytest.raises(OllamaTimeout):
        asyncio.run(provider.generate("system", "user"))


def test_ollama_timeout_bounds_waiting_for_generation_slot():
    provider = OllamaChatProvider(
        base_url="http://ollama.test",
        model="qwen3.5:4b",
        timeout=0.05,
        temperature=0.2,
        num_ctx=4096,
        num_predict=2048,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"message": {"content": "should not be called"}},
            )
        ),
    )

    async def _run():
        await provider._semaphore.acquire()
        try:
            with pytest.raises(OllamaTimeout) as exc_info:
                await provider.generate_result("system", "user")
            assert exc_info.value.reason == "generation_deadline"
        finally:
            provider._semaphore.release()
            await provider.aclose()

    asyncio.run(_run())


def test_ollama_connection_error():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    provider = make_provider(handler)
    with pytest.raises(OllamaUnavailable):
        asyncio.run(provider.generate("system", "user"))


@pytest.mark.parametrize("payload", [{"message": {}}, {"message": {"content": ""}}, {}])
def test_ollama_malformed_response(payload):
    provider = make_provider(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(OllamaResponseError):
        asyncio.run(provider.generate("system", "user"))


def test_resource_defaults_are_local_and_bounded():
    default_settings = Settings(_env_file=None)
    assert default_settings.OLLAMA_MODEL == "qwen3.5:4b"
    assert default_settings.OLLAMA_TIMEOUT == 120.0
    assert default_settings.OLLAMA_NUM_CTX == 4096
    assert default_settings.OLLAMA_NUM_PREDICT == 2048
    assert default_settings.OLLAMA_MAX_CONCURRENCY == 1
    assert settings.OLLAMA_NUM_PREDICT == 2048


def test_system_prompt_is_repository_neutral_and_grounded():
    prompt = settings.OLLAMA_SYSTEM_PROMPT

    assert "FastAPI" not in prompt
    assert "Redis" not in prompt
    assert "TruthLens" not in prompt
    assert "actual file paths and symbols" in prompt
    assert "directly calls" in prompt
    assert "complete execution path" in prompt
    assert "private internal reasoning" in prompt
    assert "every distinct direct incoming caller" in prompt
    assert "actual multi-hop incoming CALLS path" in prompt
    assert "authority for line numbers" in prompt


def test_ollama_keep_alive_and_connect_timeout():
    captured_payloads = []

    def handler(request):
        captured_payloads.append(request.content)
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "OK"}, "done": True},
        )

    provider = OllamaChatProvider(
        base_url="http://ollama.test",
        model="qwen3.5:4b",
        timeout=120.0,
        connect_timeout=3.0,
        keep_alive="15m",
        temperature=0.2,
        num_ctx=4096,
        num_predict=2048,
        transport=httpx.MockTransport(handler),
    )

    assert provider._client.timeout.connect == 3.0
    assert provider._client.timeout.read == 120.0

    async def _run():
        try:
            await provider.generate("system", "user")
        finally:
            await provider.aclose()

    asyncio.run(_run())
    assert b'"keep_alive":"15m"' in captured_payloads[0]
    assert b'"think":false' in captured_payloads[0]


def test_ollama_keep_alive_omitted_when_unset():
    captured_payloads = []

    def handler(request):
        captured_payloads.append(request.content)
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "OK"}, "done": True},
        )

    provider = make_provider(handler)

    async def _run():
        try:
            await provider.generate("system", "user")
        finally:
            await provider.aclose()

    asyncio.run(_run())
    assert b'"keep_alive"' not in captured_payloads[0]


def test_ollama_health_retries_transient_errors_then_succeeds():
    attempts = {"count": 0}

    def handler(request):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectError("transient connect error")
        if attempts["count"] == 2:
            return httpx.Response(503, json={"error": "loading"})
        return httpx.Response(200, json={"models": []})

    provider = OllamaChatProvider(
        base_url="http://ollama.test",
        model="qwen3.5:4b",
        timeout=5.0,
        connect_timeout=1.0,
        health_retries=2,
        health_retry_delay=0.0,
        temperature=0.2,
        num_ctx=4096,
        num_predict=2048,
        transport=httpx.MockTransport(handler),
    )

    async def _run():
        try:
            return await provider.health(timeout=1.0)
        finally:
            await provider.aclose()

    assert asyncio.run(_run()) is True
    assert attempts["count"] == 3


def test_ollama_health_does_not_retry_client_errors():
    attempts = {"count": 0}

    def handler(request):
        attempts["count"] += 1
        return httpx.Response(404, json={"error": "not found"})

    provider = OllamaChatProvider(
        base_url="http://ollama.test",
        model="qwen3.5:4b",
        timeout=5.0,
        connect_timeout=1.0,
        health_retries=2,
        health_retry_delay=0.0,
        temperature=0.2,
        num_ctx=4096,
        num_predict=2048,
        transport=httpx.MockTransport(handler),
    )

    async def _run():
        try:
            return await provider.health(timeout=1.0)
        finally:
            await provider.aclose()

    assert asyncio.run(_run()) is False
    assert attempts["count"] == 1
