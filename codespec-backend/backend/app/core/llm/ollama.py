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
    pass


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
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.temperature = temperature
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            transport=transport,
        )

    async def health(self, timeout: float = 2.0) -> bool:
        """Check whether the Ollama server is reachable within a short timeout."""
        try:
            response = await self._client.get(
                f"{self.base_url}/api/tags",
                timeout=min(timeout, self.timeout),
            )
            return response.status_code == 200
        except Exception:
            return False

    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        result = await self.generate_result(system_prompt, user_prompt)
        if result.complete is False:
            raise OllamaIncompleteGeneration(result)
        return result.answer

    async def generate_result(
        self, system_prompt: str, user_prompt: str
    ) -> OllamaGenerationResult:
        payload = {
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
        url = f"{self.base_url}/api/chat"

        async with self._semaphore:
            try:
                response = await self._client.post(url, json=payload)
            except httpx.TimeoutException as exc:
                raise OllamaTimeout(
                    f"Ollama timed out after {self.timeout:g} seconds"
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
        return OllamaGenerationResult(
            answer=content.strip(),
            complete=complete,
            completion_reason=reason,
            eval_count=eval_count,
        )
