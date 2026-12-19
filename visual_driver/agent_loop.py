"""ReAct-цикл визуального агента через OpenAI-compatible API."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from openai import OpenAI

from .driver import VisualDriver
from .prompts import SYSTEM_PROMPT
from .schemas import TaskCompleted, parse_action, get_openai_tools

logger = logging.getLogger(__name__)
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def load_api_key(path: str | Path | None = None) -> str | None:
    """Берет ключ из api.key, а при отсутствии файла/значения — из окружения."""
    key_path = Path(path) if path is not None else Path(__file__).resolve().parent.parent / "api.key"
    try:
        file_key = key_path.read_text(encoding="utf-8").strip()
    except OSError:
        file_key = ""
    return file_key or os.getenv("OPENAI_API_KEY")


def configure_logging(log_path: str = "visual_driver.log") -> None:
    """Настраивает синхронный вывод логов одновременно в терминал и файл."""
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[console, file_handler], force=True)


def _unsupported_tool_option(error: Exception) -> str | None:
    """Определяет параметр tools, который не поддерживает endpoint."""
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


def _log_api_http_error(error: Exception) -> None:
    """Пишет в лог тело ответов API при ошибках HTTP 400/404."""
    status_code = getattr(error, "status_code", None)
    if status_code not in {400, 404}:
        return
    response = getattr(error, "response", None)
    body = None
    if response is not None:
        try:
            body = response.text
        except Exception:
            body = None
    if not body:
        body = getattr(error, "body", None)
    logger.error("API HTTP %s response body: %s", status_code, body or str(error))


def _create_completion(client: Any, request: dict[str, Any]) -> Any:
    """Вызывает Chat Completions с fallback для endpoint без required tools."""
    try:
        return client.chat.completions.create(**request)
    except Exception as error:
        _log_api_http_error(error)
        unsupported_option = _unsupported_tool_option(error)
        if unsupported_option == "parallel_tool_calls":
            logger.warning("API не поддерживает parallel_tool_calls; повторяю запрос без параметра: %s", error)
            request.pop("parallel_tool_calls", None)
            try:
                return client.chat.completions.create(**request)
            except Exception as retry_error:
                _log_api_http_error(retry_error)
                if _unsupported_tool_option(retry_error) != "tool_choice" or request.get("tool_choice") == "auto":
                    raise
                logger.warning("API не поддерживает tool_choice='required'; повторяю запрос с auto: %s", retry_error)
                request["tool_choice"] = "auto"
                try:
                    return client.chat.completions.create(**request)
                except Exception as final_error:
                    _log_api_http_error(final_error)
                    raise
        if unsupported_option == "tool_choice" and request.get("tool_choice") != "auto":
            logger.warning("API не поддерживает tool_choice='required'; повторяю запрос с auto: %s", error)
            request["tool_choice"] = "auto"
            try:
                return client.chat.completions.create(**request)
            except Exception as retry_error:
                _log_api_http_error(retry_error)
                raise
        raise


def _emit_callback(callback: Callable[[dict[str, Any]], None] | None, event: dict[str, Any]) -> None:
    """Вызывает необязательный обработчик прогресса, не ломая агент при его ошибке."""
    if callback is None:
        return
    try:
        callback(event)
    except Exception:
        logger.exception("Ошибка callback прогресса")


def _action_signature(name: str, arguments: dict[str, Any]) -> str:
    """Создает стабильную подпись инструмента и его аргументов."""
    return json.dumps({"name": name, "arguments": arguments}, sort_keys=True, ensure_ascii=False)


def _update_repeat_counter(signature: str, previous: str | None, count: int) -> tuple[str, int]:
    """Считает текущую серию идентичных последовательных действий."""
    return signature, count + 1 if signature == previous else 1


def trim_old_images(messages: list[dict[str, Any]], keep: int = 2) -> list[dict[str, Any]]:
    """Оставляет указанное число последних изображений, сохраняя историю текста."""
    image_messages = [i for i, message in enumerate(messages)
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


def run_agent(
    task: str,
    driver: VisualDriver | None = None,
    max_steps: int | None = None,
    on_step_callback: Callable[[dict[str, Any]], None] | None = None,
    stop_event: threading.Event | None = None,
    configure_logs: bool = True,
) -> str:
    """Выполняет задачу в GUI до завершения или лимита шагов."""
    if configure_logs:
        configure_logging()
    load_dotenv()
    api_key = load_api_key()
    if not api_key:
        raise ValueError("Положите ключ в api.key или задайте OPENAI_API_KEY в окружении/.env")
    base_url = os.getenv("OPENAI_BASE_URL", DEFAULT_GEMINI_BASE_URL)
    is_gemini = "googleapis.com" in base_url.lower()
    client = OpenAI(api_key=api_key, base_url=base_url)
    model = os.getenv("MODEL_NAME", DEFAULT_GEMINI_MODEL)
    limit = max_steps if max_steps is not None else int(os.getenv("MAX_STEPS", "20"))
    driver = driver or VisualDriver()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": task},
    ]
    last_action_signature: str | None = None
    repeated_action_count = 0
    consecutive_click_count = 0
    for step in range(limit):
        if stop_event is not None and stop_event.is_set():
            return "⏹ Выполнение прервано пользователем"
        logger.info("[Step %d/%d] Захватываю экран и анализирую интерфейс", step + 1, limit)
        screenshot = driver.capture_screen()
        _emit_callback(on_step_callback, {
            "type": "step_start", "step": step + 1, "total": limit,
            "screenshot_base64": screenshot["base64_image"],
        })
        image_url: dict[str, str] = {
            "url": f"data:image/jpeg;base64,{screenshot['base64_image']}"
        }
        if not is_gemini:
            image_url["detail"] = "high"
        messages.append({"role": "user", "content": [
            {"type": "image_url", "image_url": image_url},
        ]})
        trim_old_images(messages)
        request = {
            "model": model,
            "messages": messages,
            "tools": get_openai_tools(for_gemini=is_gemini),
            "tool_choice": "auto" if is_gemini else "required",
        }
        if not is_gemini:
            request["parallel_tool_calls"] = False
        response = _create_completion(client, request)
        message = response.choices[0].message
        if stop_event is not None and stop_event.is_set():
            return "⏹ Выполнение прервано пользователем"
        if message.content:
            logger.info("[Step %d/%d] Комментарий модели: %s", step + 1, limit, message.content)
            _emit_callback(on_step_callback, {
                "type": "commentary", "step": step + 1, "total": limit,
                "text": message.content,
            })
            messages.append({"role": "assistant", "content": message.content})
        if not message.tool_calls:
            logger.warning(">>> WARNING: Model returned no tool_calls!")
            messages.append({"role": "user", "content": "Ошибка: ты не вызвал ни одного инструмента. Обязательно вызови функцию из списка tools для выполнения следующего действия."})
            continue
        messages.append({"role": "assistant", "tool_calls": [call.model_dump(exclude_none=True) for call in message.tool_calls]})
        for call in message.tool_calls:
            if stop_event is not None and stop_event.is_set():
                return "⏹ Выполнение прервано пользователем"
            action = None
            action_started = time.monotonic()
            try:
                action = parse_action(call.function.name, call.function.arguments)
                if call.function.name == "click":
                    consecutive_click_count += 1
                else:
                    consecutive_click_count = 0
                arguments = action.model_dump(exclude={"action"})
                signature = _action_signature(call.function.name, arguments)
                last_action_signature, repeated_action_count = _update_repeat_counter(
                    signature, last_action_signature, repeated_action_count
                )
                pixel_details: dict[str, tuple[int, int]] = {}
                if hasattr(action, "x") and getattr(action, "x") is not None and hasattr(action, "y") and getattr(action, "y") is not None:
                    pixel_details["point"] = driver._point(action.x, action.y, action.coord_mode)
                if hasattr(action, "start_x"):
                    pixel_details["start"] = driver._point(action.start_x, action.start_y, action.coord_mode)
                    pixel_details["end"] = driver._point(action.end_x, action.end_y, action.coord_mode)
                logger.info(">>> EXECUTE TOOL: %s(%s) -> pixels=%s",
                            call.function.name,
                            ", ".join(f"{key}={value!r}" for key, value in arguments.items()),
                            pixel_details or "n/a")
                logger.info("[Step %d/%d] Аргументы инструмента: %s",
                            step + 1, limit,
                            json.dumps(arguments, ensure_ascii=False))
                _emit_callback(on_step_callback, {
                    "type": "action", "step": step + 1, "total": limit,
                    "name": call.function.name, "arguments": arguments,
                })
                if stop_event is not None and stop_event.is_set():
                    return "⏹ Выполнение прервано пользователем"
                result = driver.execute_action(action)
            except Exception as exc:
                logger.warning("Ошибка действия %s: %s", call.function.name, exc)
                result = {"error": str(exc), "instruction": "Исправь аргументы и попробуй снова."}
                if action is None:
                    last_action_signature, repeated_action_count = None, 0
                    consecutive_click_count = 0
            if repeated_action_count >= 3:
                warning = "СИСТЕМНОЕ ПРЕДУПРЕЖДЕНИЕ: Ты зациклился, повторяя одно и то же действие 3 раза. Экран не меняется. Измени стратегию и выбери другое действие!"
                result["warning"] = warning
                logger.warning(warning)
            if consecutive_click_count >= 3:
                hint = "ПОДСКАЗКА: Ты сделал 3 клика подряд. Если нужное окно скрыто или находится на другом экране, вызови list_windows / focus_window!"
                result["hint"] = hint
                logger.warning(hint)
            _emit_callback(on_step_callback, {
                "type": "tool_result", "step": step + 1, "total": limit,
                "name": call.function.name, "result": result,
                "duration_sec": time.monotonic() - action_started,
            })
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, ensure_ascii=False)})
            if isinstance(action, TaskCompleted) and not result.get("error"):
                _emit_callback(on_step_callback, {
                    "type": "finished", "step": step + 1, "total": limit,
                    "summary": action.summary,
                })
                return action.summary
        logger.info("Завершен шаг агента %d/%d", step + 1, limit)
    result = f"Достигнут лимит шагов ({limit}); задача не подтверждена как завершенная."
    _emit_callback(on_step_callback, {"type": "finished", "step": limit, "total": limit, "summary": result})
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", help="Цель для выполнения в GUI")
    args = parser.parse_args()
    print(run_agent(args.task))
