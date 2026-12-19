"""OpenAI-compatible model helpers that do not import desktop dependencies."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def load_api_key(path: str | Path | None = None) -> str | None:
    """Load the server-side model key from api.key, then the environment."""
    key_path = Path(path) if path is not None else Path(__file__).resolve().parent.parent / "api.key"
    try:
        file_key = key_path.read_text(encoding="utf-8").strip()
    except OSError:
        file_key = ""
    return file_key or os.getenv("OPENAI_API_KEY")


def unsupported_tool_option(error: Exception) -> str | None:
    message = str(error).lower()
    unsupported = any(marker in message for marker in (
        "unsupported", "not support", "does not support", "invalid", "unknown", "unexpected keyword",
    ))
    if not unsupported:
        return None
    for option in ("parallel_tool_calls", "tool_choice", "tool choice"):
        if option in message:
            return "tool_choice" if option == "tool choice" else option
    return None


def log_api_http_error(error: Exception) -> None:
    status_code = getattr(error, "status_code", None)
    if status_code not in {400, 404}:
        return
    response = getattr(error, "response", None)
    try:
        body = response.text if response is not None else None
    except Exception:
        body = None
    if not body:
        body = getattr(error, "body", None)
    logger.error("API HTTP %s response body: %s", status_code, body or str(error))


def create_completion(client: Any, request: dict[str, Any]) -> Any:
    """Retry endpoints that do not implement optional tool-call controls."""
    try:
        return client.chat.completions.create(**request)
    except Exception as error:
        log_api_http_error(error)
        unsupported_option = unsupported_tool_option(error)
        if unsupported_option == "parallel_tool_calls":
            logger.warning("API does not support parallel_tool_calls; retrying without it: %s", error)
            request.pop("parallel_tool_calls", None)
            try:
                return client.chat.completions.create(**request)
            except Exception as retry_error:
                log_api_http_error(retry_error)
                if unsupported_tool_option(retry_error) != "tool_choice" or request.get("tool_choice") == "auto":
                    raise
                logger.warning("API does not support required tool_choice; retrying with auto: %s", retry_error)
                request["tool_choice"] = "auto"
                try:
                    return client.chat.completions.create(**request)
                except Exception as final_error:
                    log_api_http_error(final_error)
                    raise
        if unsupported_option == "tool_choice" and request.get("tool_choice") != "auto":
            logger.warning("API does not support required tool_choice; retrying with auto: %s", error)
            request["tool_choice"] = "auto"
            try:
                return client.chat.completions.create(**request)
            except Exception as retry_error:
                log_api_http_error(retry_error)
                raise
        raise


def action_signature(name: str, arguments: dict[str, Any]) -> str:
    return json.dumps({"name": name, "arguments": arguments}, sort_keys=True, ensure_ascii=False)


def update_repeat_counter(signature: str, previous: str | None, count: int) -> tuple[str, int]:
    return signature, count + 1 if signature == previous else 1


def trim_old_images(messages: list[dict[str, Any]], keep: int = 2) -> list[dict[str, Any]]:
    """Keep the requested number of recent screenshots while retaining text context."""
    image_messages = [index for index, message in enumerate(messages)
                      if isinstance(message.get("content"), list) and any(
                          isinstance(part, dict) and part.get("type") == "image_url"
                          for part in message["content"])]
    for index in image_messages[:-keep] if keep else image_messages:
        message = messages[index]
        message["content"] = [part for part in message["content"]
                              if not (isinstance(part, dict) and part.get("type") == "image_url")]
        if not message["content"]:
            message["content"] = "[Скриншот удален из контекстного окна]"
    return messages
