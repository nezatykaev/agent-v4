"""Telegram client for the central Visual Driver control plane."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

logger = logging.getLogger(__name__)
TERMINAL_STATUSES = {"completed", "stopped", "error"}
RECENT_NODE_WINDOW_SEC = 180


def _normalize_node_name(name: str) -> str:
    """Normalize case and whitespace for human-entered node names."""
    return "".join(name.split()).casefold()


def _recently_seen(node: dict, now: datetime | None = None, window_sec: int = RECENT_NODE_WINDOW_SEC) -> bool:
    seen_at = node.get("last_seen_at")
    if not seen_at:
        return False
    try:
        seen = datetime.fromisoformat(str(seen_at).replace("Z", "+00:00"))
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return timedelta(0) <= current - seen <= timedelta(seconds=window_sec)
    except (TypeError, ValueError):
        return False


def _resolve_target_node(
    nodes: list[dict],
    default_node_name: str = "",
    selected_node_name: str = "",
    now: datetime | None = None,
    recent_window_sec: int = RECENT_NODE_WINDOW_SEC,
) -> dict:
    """Prefer a selected/default live node, then any live or recently seen node."""
    available = [node for node in nodes if node.get("status") != "disabled"]
    if not available:
        raise RuntimeError("В панели пока нет зарегистрированных агентских узлов.")

    normalized_selected = _normalize_node_name(selected_node_name)
    selected = next((node for node in available
                     if normalized_selected and _normalize_node_name(node.get("node_name", ""))
                     == normalized_selected), None)
    if selected and selected.get("status") in {"online", "busy"}:
        return selected
    if selected and _recently_seen(selected, now=now, window_sec=recent_window_sec):
        return selected

    normalized_default = _normalize_node_name(default_node_name)
    default = next((node for node in available
                    if normalized_default and _normalize_node_name(node.get("node_name", ""))
                    == normalized_default), None)
    if default and default.get("status") in {"online", "busy"}:
        return default

    online = next((node for node in available if node.get("status") in {"online", "busy"}), None)
    if online:
        return online

    recent = [node for node in available
              if _recently_seen(node, now=now, window_sec=recent_window_sec)]
    if recent:
        return max(recent, key=lambda node: node.get("last_seen_at") or "")
    raise RuntimeError("Зарегистрированные узлы не отвечали недавно. Запустите агентский узел и повторите запрос.")


def _nodes_keyboard(nodes: list[dict], selected_node_name: str = "") -> InlineKeyboardMarkup:
    rows = []
    selected = _normalize_node_name(selected_node_name)
    for node in nodes:
        status = node.get("status", "offline")
        marker = "🟢" if status in {"online", "busy"} else "⚪"
        suffix = " · выбран" if _normalize_node_name(node.get("node_name", "")) == selected else ""
        rows.append([InlineKeyboardButton(
            text=f"{marker} {node['node_name']}{suffix}",
            callback_data=f"select_node:{node['id']}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _parse_allowed_ids(value: str) -> set[int]:
    """Parse one or more allowed Telegram user IDs."""
    allowed: set[int] = set()
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            allowed.add(int(item))
        except ValueError:
            logger.warning("Skipping invalid TELEGRAM_ALLOWED_USER_ID: %r", item)
    return allowed


def _help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📷 Экран", callback_data="show_screen"),
        InlineKeyboardButton(text="🛑 Остановить", callback_data="stop_task"),
    ]])


def _stop_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🛑 Остановить", callback_data="stop_task"),
    ]])


async def run_bot() -> None:
    """Poll Telegram and submit work to the authenticated central API."""
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in .env")
    allowed_ids = _parse_allowed_ids(os.getenv("TELEGRAM_ALLOWED_USER_ID", ""))
    if not allowed_ids:
        logger.warning("TELEGRAM_ALLOWED_USER_ID is empty; control commands are disabled")

    proxy = os.getenv("TELEGRAM_PROXY", "").strip()
    if proxy and "://" not in proxy:
        proxy = f"http://{proxy}"
    bot = Bot(token=token, session=AiohttpSession(proxy=proxy or None))
    dispatcher = Dispatcher()
    server_url = os.getenv("SERVER_URL", "http://server:8080").rstrip("/")
    admin_username = os.getenv("ADMIN_USERNAME", "admin")
    admin_password = os.getenv("ADMIN_PASSWORD", "")
    default_node_name = os.getenv("BOT_DEFAULT_NODE_NAME", "").strip()
    public_panel_url = os.getenv("PUBLIC_PANEL_URL", server_url).strip().rstrip("/")
    api = httpx.AsyncClient(
        base_url=server_url,
        auth=(admin_username, admin_password),
        timeout=httpx.Timeout(20.0, connect=5.0),
    )
    task_lock = asyncio.Lock()
    active_job: dict[str, str | asyncio.Task] | None = None
    selected_node_by_user: dict[int, str] = {}

    def is_authorized(user_id: int | None) -> bool:
        return user_id is not None and user_id in allowed_ids

    async def require_access(message: Message) -> bool:
        user_id = message.from_user.id if message.from_user else None
        if is_authorized(user_id):
            return True
        if not allowed_ids and user_id is not None:
            await message.answer(
                f"Доступ не настроен. Ваш Telegram user ID: {user_id}. "
                "Добавьте его в TELEGRAM_ALLOWED_USER_ID и перезапустите бота."
            )
        else:
            await message.answer("Доступ запрещен")
        return False

    async def request(method: str, path: str, **kwargs):
        response = await api.request(method, path, **kwargs)
        response.raise_for_status()
        return response

    async def choose_node(user_id: int | None = None) -> dict:
        response = await request("GET", "/api/nodes")
        nodes = response.json()
        try:
            return _resolve_target_node(
                nodes, default_node_name,
                selected_node_by_user.get(user_id, "") if user_id is not None else "",
                recent_window_sec=int(os.getenv("NODE_RECENT_FALLBACK_SEC", str(RECENT_NODE_WINDOW_SEC))),
            )
        except RuntimeError as exc:
            if not any(node.get("status") != "disabled" for node in nodes):
                raise RuntimeError(f"{exc} Откройте веб-панель: {public_panel_url}") from exc
            raise

    async def update_status(chat_id: int, message_id: int, text: str) -> None:
        try:
            await bot.edit_message_text(
                text=text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=_stop_keyboard(),
            )
        except Exception:
            logger.debug("Could not update Telegram task status", exc_info=True)

    async def watch_task(task_id: str, chat_id: int, message_id: int) -> dict:
        seen_steps = 0
        while True:
            response = await request("GET", f"/api/tasks/{task_id}")
            task = response.json()
            steps = task.get("steps", [])
            if len(steps) > seen_steps:
                latest = steps[-1]
                await update_status(
                    chat_id,
                    message_id,
                    f"Задача выполняется: {len(steps)} шаг(ов). "
                    f"{latest.get('tool_name') or latest.get('model_commentary') or ''}"[:4000],
                )
                seen_steps = len(steps)
            if task["status"] in TERMINAL_STATUSES:
                summary = task.get("summary") or task["status"]
                await update_status(chat_id, message_id, f"Задача {task['status']}: {summary}"[:4000])
                return task
            await asyncio.sleep(2)

    async def submit_task(node: dict, title: str, source: str = "telegram") -> dict:
        response = await request("POST", "/api/tasks", json={
            "node_name": node["node_name"],
            "title": title,
            "source": source,
            "max_steps": int(os.getenv("MAX_STEPS", "200")),
        })
        return response.json()

    async def send_screen(chat_id: int, user_id: int | None = None) -> None:
        node = await choose_node(user_id=user_id)
        response = await request("POST", f"/api/nodes/{node['id']}/screenshot")
        task = response.json()
        await bot.send_message(chat_id, f"Запрошен снимок узла {node['node_name']}…")
        finished = await watch_task(task["id"], chat_id, (await bot.send_message(chat_id, "Ожидаю снимок…")).message_id)
        if finished["status"] != "completed":
            raise RuntimeError(f"Не удалось получить снимок: {finished.get('summary') or finished['status']}")
        image = await request("GET", f"/api/nodes/{node['id']}/screenshot")
        await bot.send_photo(
            chat_id,
            BufferedInputFile(image.content, filename="desktop.jpg"),
            caption=f"Снимок узла {node['node_name']}",
        )

    async def execute_task(node: dict, task_text: str, status_message: Message) -> None:
        nonlocal active_job
        try:
            task = await submit_task(node, task_text)
            async with task_lock:
                if active_job is not None:
                    active_job["id"] = task["id"]
            finished = await watch_task(task["id"], status_message.chat.id, status_message.message_id)
            steps = finished.get("steps", [])
            screenshot_url = next((step.get("screenshot_url") for step in reversed(steps) if step.get("screenshot_url")), None)
            if screenshot_url:
                image = await request("GET", screenshot_url)
                await bot.send_photo(
                    status_message.chat.id,
                    BufferedInputFile(image.content, filename="result.jpg"),
                    caption=(finished.get("summary") or finished["status"])[:1024],
                )
        except Exception as exc:
            logger.exception("Telegram task failed")
            await bot.send_message(status_message.chat.id, f"Ошибка задачи: {exc}")
        finally:
            async with task_lock:
                if active_job is not None and active_job.get("worker") is asyncio.current_task():
                    active_job = None

    @dispatcher.message(CommandStart())
    async def command_start(message: Message) -> None:
        if await require_access(message):
            await message.answer(
                "Отправьте текстовую задачу для GUI-узла.\n"
                "/screen — снимок экрана\n/nodes — список и выбор узла\n"
                "/node <имя> — выбрать узел\n/stop — остановить задачу\n/help — справка",
                reply_markup=_help_keyboard(),
            )

    @dispatcher.message(Command("help"))
    async def command_help(message: Message) -> None:
        if await require_access(message):
            await message.answer(
                "Текстовое сообщение ставит задачу в очередь центрального сервера. "
                "Доступ разрешен только ID из TELEGRAM_ALLOWED_USER_ID.",
                reply_markup=_help_keyboard(),
            )

    @dispatcher.message(Command("screen"))
    async def command_screen(message: Message) -> None:
        if not await require_access(message):
            return
        try:
            await send_screen(message.chat.id, message.from_user.id if message.from_user else None)
        except Exception as exc:
            logger.exception("Could not request a screenshot")
            await message.answer(f"Не удалось получить снимок экрана: {exc}")

    @dispatcher.message(Command("nodes"))
    async def command_nodes(message: Message) -> None:
        if not await require_access(message):
            return
        try:
            nodes = (await request("GET", "/api/nodes")).json()
        except Exception as exc:
            await message.answer(f"Не удалось получить список узлов: {exc}")
            return
        if not nodes:
            await message.answer(f"Узлы не зарегистрированы. Добавьте узел в панели: {public_panel_url}")
            return
        user_id = message.from_user.id if message.from_user else None
        selected = selected_node_by_user.get(user_id, "") if user_id is not None else ""
        lines = ["Зарегистрированные узлы:"]
        for node in nodes:
            marker = "🟢 online" if node.get("status") in {"online", "busy"} else "⚪ offline"
            lines.append(f"{marker} · {node['node_name']}")
        lines.append("Выберите узел для этого чата:")
        await message.answer("\n".join(lines), reply_markup=_nodes_keyboard(nodes, selected))

    @dispatcher.message(Command("node"))
    async def command_node(message: Message) -> None:
        if not await require_access(message):
            return
        requested = (message.text or "").partition(" ")[2].strip()
        if not requested:
            await message.answer("Укажите имя узла: /node home 1 или используйте /nodes")
            return
        try:
            nodes = (await request("GET", "/api/nodes")).json()
        except Exception as exc:
            await message.answer(f"Не удалось получить список узлов: {exc}")
            return
        node = next((item for item in nodes
                     if _normalize_node_name(item.get("node_name", "")) == _normalize_node_name(requested)), None)
        if node is None or node.get("status") == "disabled":
            await message.answer(f"Узел «{requested}» не найден. Используйте /nodes для списка.")
            return
        try:
            node = _resolve_target_node([node], selected_node_name=requested)
        except RuntimeError as exc:
            await message.answer(str(exc))
            return
        if message.from_user:
            selected_node_by_user[message.from_user.id] = node["node_name"]
        await message.answer(f"Активный узел для вас: {node['node_name']}.")

    @dispatcher.callback_query(F.data.startswith("select_node:"))
    async def callback_select_node(callback: CallbackQuery) -> None:
        if not is_authorized(callback.from_user.id):
            await callback.answer("Доступ запрещен", show_alert=True)
            return
        node_id = (callback.data or "").partition(":")[2]
        try:
            nodes = (await request("GET", "/api/nodes")).json()
            node = next(item for item in nodes if item.get("id") == node_id)
        except Exception:
            await callback.answer("Узел не найден", show_alert=True)
            return
        recent_window = int(os.getenv("NODE_RECENT_FALLBACK_SEC", str(RECENT_NODE_WINDOW_SEC)))
        if (node.get("status") == "disabled"
                or (node.get("status") not in {"online", "busy"}
                    and not _recently_seen(node, window_sec=recent_window))):
            await callback.answer("Узел сейчас недоступен", show_alert=True)
            return
        selected_node_by_user[callback.from_user.id] = node["node_name"]
        await callback.answer(f"Выбран узел {node['node_name']}")
        if callback.message:
            await callback.message.edit_reply_markup(
                reply_markup=_nodes_keyboard(nodes, node["node_name"]),
            )

    async def stop_active_job(message: Message | None = None, callback: CallbackQuery | None = None) -> None:
        user_id = message.from_user.id if message and message.from_user else callback.from_user.id if callback else None
        if not is_authorized(user_id):
            if message:
                await message.answer("Доступ запрещен")
            elif callback:
                await callback.answer("Доступ запрещен", show_alert=True)
            return
        task_id = active_job.get("id") if active_job else None
        if task_id:
            try:
                response = await request("POST", f"/api/tasks/{task_id}/stop")
                text = response.json().get("message", "Остановка запрошена")
            except Exception as exc:
                text = f"Не удалось остановить задачу: {exc}"
        else:
            text = "Сейчас нет активной задачи."
        if message:
            await message.answer(text)
        elif callback:
            await callback.answer(text)

    @dispatcher.message(Command("stop"))
    async def command_stop(message: Message) -> None:
        await stop_active_job(message=message)

    @dispatcher.callback_query(F.data == "stop_task")
    async def callback_stop(callback: CallbackQuery) -> None:
        await stop_active_job(callback=callback)

    @dispatcher.callback_query(F.data == "show_screen")
    async def callback_screen(callback: CallbackQuery) -> None:
        if not is_authorized(callback.from_user.id):
            await callback.answer("Доступ запрещен", show_alert=True)
            return
        await callback.answer()
        try:
            await send_screen(callback.message.chat.id, callback.from_user.id)
        except Exception as exc:
            logger.exception("Could not request a screenshot")
            await callback.message.answer(f"Не удалось получить снимок экрана: {exc}")

    @dispatcher.message(F.text)
    async def text_task(message: Message) -> None:
        nonlocal active_job
        text = (message.text or "").strip()
        if not text or text.startswith("/") or not await require_access(message):
            return
        async with task_lock:
            if active_job is not None and not active_job["worker"].done():
                await message.answer("Отслеживается задача. Дождитесь завершения или нажмите /stop.")
                return
            try:
                node = await choose_node(user_id=message.from_user.id if message.from_user else None)
            except Exception as exc:
                await message.answer(str(exc))
                return
            status_message = await message.answer(
                f"Ставлю задачу в очередь на узел {node['node_name']}…",
                reply_markup=_stop_keyboard(),
            )
            worker = asyncio.create_task(execute_task(node, text, status_message))
            active_job = {"id": "", "worker": worker}

    try:
        logger.info("Telegram bot starting; %d allowed user IDs; server=%s", len(allowed_ids), server_url)
        await dispatcher.start_polling(bot)
    finally:
        if active_job and isinstance(active_job.get("worker"), asyncio.Task):
            active_job["worker"].cancel()
        await api.aclose()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run_bot())
