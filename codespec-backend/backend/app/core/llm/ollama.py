from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class OllamaError(RuntimeError):
    """Base Ollama integration error."""


class OllamaUnavailable(OllamaError):
    pass


class OllamaTimeout(OllamaError):
    def __init__(self, message: str, reason: str | None = None) -> None:
        self.reason = reason
        super().__init__(message)


class OllamaModelUnavailable(OllamaError):
    pass


class OllamaResponseError(OllamaError):
    pass


@dataclass(frozen=True)
class OllamaGenerationResult:
    answer: str
    complete: bool | None
    completion_reason: str | None = None
    eval_count: int | None = None
    prompt_eval_count: int | None = None


class OllamaIncompleteGeneration(OllamaError):
    def __init__(self, result: OllamaGenerationResult) -> None:
        self.result = result
        super().__init__(
            f"Ollama generation incomplete"
            + (f" (reason: {result.completion_reason})" if result.completion_reason else "")
        )


class OllamaChatProvider:
    def __init__(
        self,
        base_url: str,
        model: str,
        timeout: float,
        temperature: float,
        num_ctx: int,
        num_predict: int,
        max_concurrency: int = 1,
        keep_alive: str | None = None,
        connect_timeout: float = 5.0,
        health_retries: int = 2,
        health_retry_delay: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.connect_timeout = min(connect_timeout, timeout)
        self.temperature = temperature
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.keep_alive = keep_alive.strip() if isinstance(keep_alive, str) and keep_alive.strip() else None
        self.health_retries = max(0, health_retries)
        self.health_retry_delay = max(0.0, health_retry_delay)
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=self.connect_timeout),
            transport=transport,
        )

    async def aclose(self) -> None:
        """Close the shared asynchronous HTTP client."""
        await self._client.aclose()

    async def health(self, timeout: float = 2.0) -> bool:
        """Check whether the Ollama server is reachable with bounded transient retries."""
        request_timeout = httpx.Timeout(
            min(timeout, self.timeout),
            connect=min(self.connect_timeout, timeout, self.timeout),
        )
        attempts = self.health_retries + 1
        for attempt in range(attempts):
            try:
                response = await self._client.get(
                    f"{self.base_url}/api/tags",
                    timeout=request_timeout,
                )
                if response.status_code == 200:
                    return True
                if response.status_code < 500:
                    return False
            except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError):
                pass
            except Exception:
                return False

            if attempt < attempts - 1 and self.health_retry_delay > 0:
                await asyncio.sleep(self.health_retry_delay * (2 ** attempt))
        return False

    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        result = await self.generate_result(system_prompt, user_prompt)
        if result.complete is False:
            raise OllamaIncompleteGeneration(result)
        return result.answer

    async def _post_generation(
        self, url: str, payload: dict[str, Any]
    ) -> httpx.Response:
        async with self._semaphore:
            return await self._client.post(url, json=payload)

    async def generate_result(
        self, system_prompt: str, user_prompt: str
    ) -> OllamaGenerationResult:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "think": False,
            "stream": False,
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict,
            },
        }
        if self.keep_alive is not None:
            payload["keep_alive"] = self.keep_alive
        url = f"{self.base_url}/api/chat"

        try:
            response = await asyncio.wait_for(
                self._post_generation(url, payload),
                timeout=self.timeout,
            )
        except asyncio.TimeoutError as exc:
            raise OllamaTimeout(
                f"Ollama generation exceeded {self.timeout:g} seconds",
                reason="generation_deadline",
            ) from exc
        except httpx.TimeoutException as exc:
            raise OllamaTimeout(
                f"Ollama timed out after {self.timeout:g} seconds",
                reason=type(exc).__name__,
            ) from exc
        except httpx.RequestError as exc:
            raise OllamaUnavailable(
                f"Ollama is unavailable at {self.base_url}"
            ) from exc

        if response.status_code == 404:
            raise OllamaModelUnavailable(
                f"Ollama model '{self.model}' is not available"
            )
        if response.status_code >= 400:
            raise OllamaUnavailable(
                f"Ollama returned HTTP {response.status_code}"
            )

        try:
            data: dict[str, Any] = response.json()
            content = data["message"]["content"]
        except (ValueError, KeyError, TypeError) as exc:
            raise OllamaResponseError("Ollama returned a malformed response") from exc
        if not isinstance(content, str) or not content.strip():
            raise OllamaResponseError("Ollama returned an empty response")
        done_reason_value = data.get("done_reason")
        done_reason = (
            done_reason_value.strip()
            if isinstance(done_reason_value, str) and done_reason_value.strip()
            else None
        )
        eval_count_value = data.get("eval_count")
        eval_count = (
            eval_count_value
            if isinstance(eval_count_value, int)
            and not isinstance(eval_count_value, bool)
            and eval_count_value >= 0
            else None
        )
        prompt_eval_count_value = data.get("prompt_eval_count")
        prompt_eval_count = (
            prompt_eval_count_value
            if isinstance(prompt_eval_count_value, int)
            and not isinstance(prompt_eval_count_value, bool)
            and prompt_eval_count_value >= 0
            else None
        )
        done_value = data.get("done")
        token_limit_reasons = {
            "length",
            "limit",
            "max_length",
            "max_output_tokens",
            "max_tokens",
            "token_limit",
        }
        if done_value is False or (
            done_reason is not None and done_reason.casefold() in token_limit_reasons
        ):
            complete: bool | None = False
        elif done_value is True or done_reason is not None:
            complete = True
        else:
            complete = None
        reason = done_reason or ("incomplete" if done_value is False else None)
        if complete is False:
            logger.warning(
                "Ollama generation incomplete (model=%s, reason=%s, prompt_eval_count=%s, "
                "eval_count=%s, num_ctx=%d, num_predict=%d)",
                self.model,
                reason,
                prompt_eval_count,
                eval_count,
                self.num_ctx,
                self.num_predict,
            )
        return OllamaGenerationResult(
            answer=content.strip(),
            complete=complete,
            completion_reason=reason,
            eval_count=eval_count,
            prompt_eval_count=prompt_eval_count,
        )
