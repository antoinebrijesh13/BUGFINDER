from __future__ import annotations

import json
import time
from json import JSONDecodeError
from typing import Any, Protocol, TypedDict

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional dependency
    load_dotenv = None

try:
    from openai import (
        APIConnectionError,
        APITimeoutError,
        APIStatusError,
        InternalServerError,
        OpenAI,
        RateLimitError,
    )
except ImportError as exc:  # pragma: no cover - surfaced at runtime if dependency is missing.
    raise ImportError(
        "The 'openai' package is required for LLMClient. Install it with: pip install openai"
    ) from exc


class Message(TypedDict):
    role: str
    content: str


class LoggerProtocol(Protocol):
    def log(self, event: dict[str, Any]) -> None:
        """Log an event payload."""


class LLMClient:
    """Small transport layer for chat-style LLM calls.

    This client keeps a narrow responsibility:
    - send role/content messages to an LLM API
    - return plain assistant text
    - handle retries, timeout, and optional JSON mode
    """

    def __init__(
        self,
        model: str,
        temperature: float = 0.2,
        max_tokens: int = 4096,
        timeout: int = 60,
        logger: LoggerProtocol | None = None,
        json_mode: bool = False,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        if load_dotenv is not None:
            # Auto-load API credentials from .env when available.
            load_dotenv()

        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.logger = logger
        self.json_mode = json_mode
        self._max_retries = 3

        self._client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
        )

    def chat(self, messages: list[dict[str, str]], json_mode: bool | None = None) -> str:
        """Send chat messages and return assistant text.

        Args:
            messages: A list of chat messages with 'role' and 'content'.
            json_mode: Optional per-call override. If enabled, asks the model for JSON
                and validates the response can be parsed as JSON.
        """
        self._validate_messages(messages)
        use_json_mode = self.json_mode if json_mode is None else json_mode

        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                response_text = self._call_api(messages, use_json_mode)
                self._log_event(messages=messages, response=response_text)
                return response_text
            except Exception as exc:
                last_error = exc
                is_transient = self._is_transient_error(exc)
                if attempt >= self._max_retries or not is_transient:
                    self._log_event(messages=messages, response="", error=str(exc))
                    raise
                time.sleep(2 ** (attempt - 1))

        # Defensive fallback. The loop should always return or raise first.
        raise RuntimeError("LLM call failed without a captured exception.") from last_error

    def _call_api(self, messages: list[dict[str, str]], json_mode: bool) -> str:
        kwargs: dict[str, Any] = {}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        completion = self._client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            timeout=self.timeout,
            **kwargs,
        )
        response_text = completion.choices[0].message.content or ""

        if json_mode:
            response_text = self._parse_json_response(response_text)

        return response_text

    def _parse_json_response(self, response_text: str) -> str:
        try:
            parsed = json.loads(response_text)
        except JSONDecodeError as exc:
            raise ValueError("json_mode=True but model response was not valid JSON.") from exc
        return json.dumps(parsed, ensure_ascii=False)

    def _is_transient_error(self, error: Exception) -> bool:
        if isinstance(
            error,
            (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError),
        ):
            return True
        if isinstance(error, APIStatusError):
            return error.status_code >= 500
        return False

    def _validate_messages(self, messages: list[dict[str, str]]) -> None:
        if not isinstance(messages, list) or not messages:
            raise ValueError("messages must be a non-empty list of role/content dictionaries.")

        for message in messages:
            if not isinstance(message, dict):
                raise ValueError("each message must be a dictionary.")
            if "role" not in message or "content" not in message:
                raise ValueError("each message must include 'role' and 'content'.")
            if not isinstance(message["role"], str) or not isinstance(message["content"], str):
                raise ValueError("message 'role' and 'content' must both be strings.")

    def _log_event(
        self,
        messages: list[dict[str, str]],
        response: str,
        error: str | None = None,
    ) -> None:
        if self.logger is None:
            return
        payload: dict[str, Any] = {
            "stage": "llm_call",
            "messages": messages,
            "response": response,
        }
        if error is not None:
            payload["error"] = error
        self.logger.log(payload)
