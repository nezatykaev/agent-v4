"""Central FastAPI control plane for multiple Visual Driver nodes."""

from __future__ import annotations

import base64
import hashlib
import asyncio
import json
import logging
import math
import os
import re
import secrets
import shlex
import tarfile
import threading
import time
import uuid
from io import BytesIO
from contextlib import asynccontextmanager
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials, HTTPBearer, HTTPAuthorizationCredentials
import httpx
from openai import OpenAI
from PIL import Image, ImageChops, ImageDraw
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from .prompts import SYSTEM_PROMPT
from .schemas import TaskCompleted, get_openai_tools, parse_action
from .model_client import (
    action_signature as _action_signature,
    create_completion as _create_completion,
    load_api_key,
    trim_old_images,
    update_repeat_counter as _update_repeat_counter,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

from .database import AgentNode, Artifact, Base, Task, TaskStep, make_engine, make_session_factory, utc_now

logger = logging.getLogger(__name__)
basic_auth = HTTPBasic(auto_error=False)
bearer_auth = HTTPBearer(auto_error=False)
MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS = 10


def _task_step_history(steps: list[TaskStep]) -> str:
    """Render persisted actions and results as concise, readable context."""
    if not steps:
        return "История выполненных шагов пока пуста."
    recent_steps = steps[-15:]
    omitted = len(steps) - len(recent_steps)
    lines = ["История выполненных шагов в этой задаче:"]
    if omitted:
        lines.append(f"(Пропущено более ранних шагов: {omitted}; показаны последние 15.)")
    for step in recent_steps:
        if step.tool_name == "user_followup":
            lines.append(f"- Шаг {step.step_num}: уточнение пользователя -> {(step.tool_result or '')[:1000]}")
            continue
        arguments = json.dumps(step.tool_args or {}, ensure_ascii=False, separators=(",", ":"))[:500]
        result = (step.tool_result or "Результат еще не сохранен").replace("\n", " ")[:1000]
        action = step.tool_name or "ожидание"
        commentary = (getattr(step, "model_commentary", None) or "").replace("\n", " ")[:300]
        thought = f" | Анализ: {commentary}" if commentary else ""
        lines.append(f"- Шаг {step.step_num}: {action}({arguments}){thought} -> Результат: {result}")
    return "\n".join(lines)


def _trim_previous_step_summaries(messages: list[dict[str, Any]]) -> None:
    """Keep only the latest DB-generated step summary in the message history."""
    for message in messages[:-1]:
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            continue
        message["content"] = [
            part for part in content
            if not (isinstance(part, dict) and part.get("type") == "text"
                    and str(part.get("text", "")).startswith((
                        "История выполненных шагов в этой задаче:",
                        "Сейчас шаг ",
                        "⚠️ СИСТЕМНОЕ УВЕДОМЛЕНИЕ:",
                    )))
        ]


def _screenshot_diff_percent(previous: bytes, current: bytes) -> float:
    """Return the percentage of materially changed pixels in two screenshots."""
    with Image.open(BytesIO(previous)) as previous_image, Image.open(BytesIO(current)) as current_image:
        previous_small = previous_image.convert("RGB").resize((64, 64), Image.Resampling.LANCZOS)
        current_small = current_image.convert("RGB").resize((64, 64), Image.Resampling.LANCZOS)
    histogram = ImageChops.difference(previous_small, current_small).convert("L").histogram()
    changed = sum(histogram[24:])
    return changed * 100 / (64 * 64)


def _click_pixel(args: dict[str, Any], size: tuple[int, int]) -> tuple[int, int]:
    mode = args.get("coord_mode", "norm_1000")
    if mode == "pixels":
        x, y = float(args["x"]), float(args["y"])
    else:
        scale = 1 if mode == "norm_1" else 1000
        x = float(args["x"]) * (size[0] - 1) / scale
        y = float(args["y"]) * (size[1] - 1) / scale
    return min(max(round(x), 0), size[0] - 1), min(max(round(y), 0), size[1] - 1)


def _normalized_click(args: dict[str, Any], size: tuple[int, int]) -> tuple[float, float]:
    mode = args.get("coord_mode", "norm_1000")
    if mode == "norm_1":
        return float(args["x"]) * 1000, float(args["y"]) * 1000
    if mode == "pixels":
        return float(args["x"]) * 1000 / max(1, size[0] - 1), float(args["y"]) * 1000 / max(1, size[1] - 1)
    return float(args["x"]), float(args["y"])


def _screenshot_diff_metrics(previous: bytes, current: bytes,
                             click_args: dict[str, Any]) -> tuple[float, float]:
    """Return changed-pixel percentages globally and within a 160px click ROI."""
    with Image.open(BytesIO(previous)) as previous_source, Image.open(BytesIO(current)) as current_source:
        previous_image = previous_source.convert("RGB")
        current_image = current_source.convert("RGB")
    global_diff = _screenshot_diff_percent(previous, current)
    previous_center = _click_pixel(click_args, previous_image.size)
    if click_args.get("coord_mode") == "pixels":
        current_args = {
            **click_args,
            "x": float(click_args["x"]) * current_image.width / previous_image.width,
            "y": float(click_args["y"]) * current_image.height / previous_image.height,
        }
    else:
        current_args = click_args
    current_center = _click_pixel(current_args, current_image.size)

    def crop_roi(image: Image.Image, center: tuple[int, int]) -> Image.Image:
        left, top = max(0, center[0] - 80), max(0, center[1] - 80)
        right, bottom = min(image.width, center[0] + 80), min(image.height, center[1] + 80)
        return image.crop((left, top, right, bottom)).resize((160, 160), Image.Resampling.LANCZOS)

    previous_roi = crop_roi(previous_image, previous_center)
    current_roi = crop_roi(current_image, current_center)
    local_histogram = ImageChops.difference(previous_roi, current_roi).convert("L").histogram()
    local_diff = sum(local_histogram[24:]) * 100 / (160 * 160)
    return global_diff, local_diff


def _screenshot_before_action(steps: list[TaskStep], action_step: TaskStep,
                              artifact_root: Path) -> bytes | None:
    action_index = next((index for index, step in enumerate(steps) if step is action_step), -1)
    if action_index < 0:
        return None
    for step in reversed(steps[:action_index + 1]):
        if not step.screenshot_path:
            continue
        path = (artifact_root / step.screenshot_path).resolve()
        if artifact_root not in path.parents:
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None
    return None


def _two_clicks_stagnant(steps: list[TaskStep], current_image: bytes,
                         artifact_root: Path) -> tuple[bool, dict[str, Any] | None]:
    """Detect two nearby clicks that each produced neither global nor local change."""
    actions = [step for step in steps if step.tool_name != "rate_limit_wait"]
    if len(actions) < 2 or any(step.tool_name not in {"click", "double_click"} for step in actions[-2:]):
        return False, None
    first, second = actions[-2:]
    first_args, second_args = first.tool_args or {}, second.tool_args or {}
    if not all("x" in args and "y" in args for args in (first_args, second_args)):
        return False, None
    first_image = _screenshot_before_action(steps, first, artifact_root)
    second_image = _screenshot_before_action(steps, second, artifact_root)
    if not first_image or not second_image:
        return False, None
    try:
        with Image.open(BytesIO(first_image)) as source:
            first_size = source.size
        with Image.open(BytesIO(second_image)) as source:
            second_size = source.size
        first_point = _normalized_click(first_args, first_size)
        second_point = _normalized_click(second_args, second_size)
        if math.dist(first_point, second_point) >= 20:
            return False, None
        first_diff = _screenshot_diff_metrics(first_image, second_image, first_args)
        second_diff = _screenshot_diff_metrics(second_image, current_image, second_args)
    except Exception:
        logger.warning("Не удалось оценить застой после двух кликов", exc_info=True)
        return False, None
    first_unchanged = first_diff[0] < 0.5 and first_diff[1] < 3.0
    second_unchanged = second_diff[0] < 0.5 and second_diff[1] < 3.0
    return first_unchanged and second_unchanged, second_args


def _annotate_previous_click(image_bytes: bytes, step: TaskStep | None) -> bytes:
    """Mark the most recent normalized click on the current screenshot."""
    args = (step.tool_args or {}) if step else {}
    if not step or step.tool_name not in {"click", "double_click"} or "x" not in args or "y" not in args:
        return image_bytes
    with Image.open(BytesIO(image_bytes)) as source:
        image = source.convert("RGB")
    mode = args.get("coord_mode", "norm_1000")
    if mode == "pixels":
        x, y = round(float(args["x"])), round(float(args["y"]))
    else:
        scale = 1 if mode == "norm_1" else 1000
        x = round(float(args["x"]) * (image.width - 1) / scale)
        y = round(float(args["y"]) * (image.height - 1) / scale)
    x = min(max(x, 0), image.width - 1)
    y = min(max(y, 0), image.height - 1)
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.ellipse((x - 14, y - 14, x + 14, y + 14), outline=(255, 35, 90, 150), width=2)
    label = f"PREV CLICK ({args['x']}, {args['y']})"
    bounds = draw.textbbox((0, 0), label)
    label_width = bounds[2] + 8
    label_x = x + 18 if x + 18 + label_width <= image.width else x - 18 - label_width
    if 0 <= label_x and label_width <= image.width:
        label_y = min(max(0, y - bounds[3] // 2), max(0, image.height - bounds[3] - 6))
        draw.rounded_rectangle((label_x, label_y, label_x + label_width, label_y + bounds[3] + 6),
                               radius=3, fill=(25, 15, 20, 100))
        draw.text((label_x + 4, label_y + 3), label, fill=(255, 90, 130, 180))
    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    output = BytesIO()
    image.save(output, format="JPEG", quality=90)
    return output.getvalue()


def _compress_screenshot(image_bytes: bytes, max_side: int = 1024, quality: int = 85) -> bytes:
    """Resize wide screenshots only, preserving detail on compact displays."""
    with Image.open(BytesIO(image_bytes)) as source:
        image = source.convert("RGB")
    if image.width > max_side:
        scale = max_side / image.width
        image = image.resize((max(1, round(image.width * scale)),
                              max(1, round(image.height * scale))), Image.Resampling.LANCZOS)
    output = BytesIO()
    image.save(output, format="JPEG", quality=quality, optimize=True)
    return output.getvalue()


def _repeats_recent_click(action: Any, steps: list[TaskStep], static_click_streak: bool = False) -> bool:
    """Reject a third click in a static, unchanged region."""
    if action.action != "click":
        return False
    if not static_click_streak:
        return False
    recent = [step for step in steps if step.tool_name != "rate_limit_wait"]
    if len(recent) < 2 or any(step.tool_name not in {"click", "double_click"} for step in recent[-2:]):
        return False
    candidate_args = action.model_dump(exclude={"action"})
    args_a, args_b = recent[-2].tool_args or {}, recent[-1].tool_args or {}
    if not all("x" in args and "y" in args for args in (candidate_args, args_a, args_b)):
        return False
    candidate_point = _normalized_click(candidate_args, (1001, 1001))
    points = [_normalized_click(args, (1001, 1001)) for args in (args_a, args_b)]
    return all(math.dist(left, right) < 20 for left, right in (
        (points[0], points[1]), (points[1], candidate_point),
    ))


class NodeCreate(BaseModel):
    node_name: str = Field(min_length=2, max_length=64, pattern=r"^[\w\sа-яА-ЯёЁ.-]{2,64}$")


class NodeRegistration(BaseModel):
    node_name: str = Field(min_length=1, max_length=128)
    hostname: str = Field(default="", max_length=255)
    version: str | None = Field(default=None, max_length=64)
    capabilities: dict[str, Any] | None = None


class TaskCreate(BaseModel):
    node_name: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=10000)
    source: Literal["web", "cli", "telegram", "mcp"] = "web"
    max_steps: int | None = Field(default=None, ge=1, le=10000)
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)


class NodeClick(BaseModel):
    x: float = Field(ge=0, le=1000)
    y: float = Field(ge=0, le=1000)


class StepEvent(BaseModel):
    step_num: int = Field(ge=1)
    event_type: Literal["step_start", "commentary", "action", "tool_result"]
    model_commentary: str | None = Field(default=None, max_length=10000)
    tool_name: str | None = Field(default=None, max_length=64)
    tool_args: dict[str, Any] | None = None
    tool_result: str | None = Field(default=None, max_length=30000)
    step_duration_sec: float | None = Field(default=None, ge=0)
    screenshot_base64: str | None = Field(default=None, max_length=11_200_000)


class TaskFinish(BaseModel):
    status: Literal["completed", "stopped", "error"]
    summary: str | None = Field(default=None, max_length=30000)
    model_name: str | None = Field(default=None, max_length=128)


class NodeDecisionRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=64)
    base64_image: str = Field(min_length=1, max_length=11_200_000)
    resolution: dict[str, int] = Field(default_factory=dict)
    windows: list[str] | None = None
    last_tool_result: Any = None


class NodeActionResult(BaseModel):
    step_num: int = Field(ge=1)
    action_type: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: Any = None


class TaskFollowup(BaseModel):
    message: str = Field(min_length=1, max_length=10000)
    max_steps: int | None = Field(default=None, ge=1, le=10000)
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)


class ServerSettingsUpdate(BaseModel):
    model_name: str = Field(min_length=1, max_length=128)
    fallback_model_name: str = Field(default="", max_length=128)
    openai_base_url: str = Field(min_length=8, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096)
    max_steps: int = Field(default=200, ge=1, le=10000)


settings_lock = threading.Lock()


def write_dotenv_setting(path: Path, key: str, value: str) -> None:
    """Update a .env bind mount in place instead of replacing its inode."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    assignment = f'{key}="{escaped}"'
    updated = False
    output: list[str] = []
    for line in lines:
        if re.match(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=", line):
            if not updated:
                output.append(assignment)
                updated = True
        else:
            output.append(line)
    if not updated:
        output.append(assignment)
    with path.open("w", encoding="utf-8") as env_file:
        env_file.write("\n".join(output) + "\n")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _aware_utc(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _node_recently_active(node: AgentNode, window_sec: int | None = None) -> bool:
    seen_at = _aware_utc(node.last_seen_at)
    grace = window_sec if window_sec is not None else int(os.getenv("NODE_RECENT_FALLBACK_SEC", "180"))
    return seen_at is not None and (utc_now() - seen_at).total_seconds() <= grace


def _model_error_detail(error: Exception) -> str:
    """Extract a provider's safe human-readable message from OpenAI SDK errors."""
    response = getattr(error, "response", None)
    body: Any = None
    if response is not None:
        try:
            body = response.json()
        except Exception:
            body = None
    if body is None:
        body = getattr(error, "body", None)
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (TypeError, ValueError):
            pass
    if isinstance(body, list) and body:
        body = body[0]
    details = body.get("error", body) if isinstance(body, dict) else {}
    message = details.get("message") if isinstance(details, dict) else None
    if isinstance(message, str) and "location is not supported" in message.lower():
        return (
            "Провайдер отклонил запрос: регион пользователя не поддерживается этим API. "
            "Выберите доступный в вашем регионе провайдер или API endpoint в настройках сервера."
        )
    status_code = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    if message:
        return f"HTTP {status_code}: {message}" if status_code else message
    return str(error)


def _model_error_body(error: Exception) -> str:
    response = getattr(error, "response", None)
    if response is not None:
        try:
            text = response.text
            if text:
                return text
        except Exception:
            pass
    body = getattr(error, "body", None)
    if isinstance(body, str):
        return body
    if body is not None:
        return json.dumps(body, ensure_ascii=False, default=str)
    return ""


def _model_status_code(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    status_code = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    try:
        return int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        return None


def _is_transient_vlm_error(error: Exception) -> bool:
    """Recognize temporary provider overloads and transport failures."""
    if _model_status_code(error) in {502, 503, 504}:
        return True
    if "high demand" in f"{error} {_model_error_body(error)}".lower():
        return True
    current: BaseException | None = error
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, (httpx.TransportError, ConnectionError, TimeoutError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def _rate_limit_retry_seconds(error: Exception, default: float = 40.0) -> float:
    """Read Google retryDelay/Retry-After hints, falling back to 40 seconds."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    retry_after = headers.get("retry-after") if hasattr(headers, "get") else None
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            pass
    body = _model_error_body(error)
    patterns = (
        r"retry\s+in\s+(\d+(?:\.\d+)?)\s*s(?:ec(?:onds?)?)?",
        r"retryDelay\s*[=:]\s*[\"']?(\d+(?:\.\d+)?)\s*s?",
    )
    for pattern in patterns:
        match = re.search(pattern, body, flags=re.IGNORECASE)
        if match:
            return max(0.0, float(match.group(1)))
    return default


def _configured_vlm_proxy() -> str | None:
    """Use an explicit VLM proxy, then standard proxies, then the existing bot proxy."""
    proxy = next((os.getenv(name, "").strip() for name in (
        "VLM_PROXY", "OPENAI_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "TELEGRAM_PROXY",
    ) if os.getenv(name, "").strip()), None)
    if proxy and "://" not in proxy:
        proxy = f"http://{proxy}"
    return proxy


def _uses_ollama(base_url: str, model_name: str) -> bool:
    """Detect Ollama endpoints and common local vision model names."""
    parsed = urlsplit(base_url)
    try:
        local_port = parsed.port == 11434
    except ValueError:
        local_port = False
    return local_port or any(
        marker in f"{base_url} {model_name}".lower()
        for marker in ("ollama", "qwen", "gemma")
    )


def create_app(engine_override=None) -> FastAPI:
    """Build an app instance; tests can inject an isolated SQLite engine."""
    engine = engine_override or make_engine()
    session_factory = make_session_factory(engine)
    artifact_root = Path(os.getenv("ARTIFACTS_DIR", str(PROJECT_ROOT / "data" / "artifacts"))).resolve()
    attachment_root = Path(os.getenv("ATTACHMENTS_DIR", str(PROJECT_ROOT / "data" / "attachments"))).resolve()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if os.getenv("AUTO_CREATE_TABLES", "false").lower() == "true":
            Base.metadata.create_all(bind=engine)
        yield

    app = FastAPI(title="Visual Driver Control Plane", version="1.0.0", lifespan=lifespan)
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.artifact_root = artifact_root
    app.state.attachment_root = attachment_root

    def get_db(request: Request):
        db = request.app.state.session_factory()
        try:
            yield db
        finally:
            db.close()

    def require_admin(credentials: HTTPBasicCredentials | None = Depends(basic_auth)) -> str:
        username = os.getenv("ADMIN_USERNAME", "admin")
        password = os.getenv("ADMIN_PASSWORD", "")
        if credentials is None or not password:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Panel credentials are not configured or were not supplied",
                headers={"WWW-Authenticate": "Basic"},
            )
        valid = secrets.compare_digest(credentials.username, username) and secrets.compare_digest(
            credentials.password, password
        )
        if not valid:
            raise HTTPException(status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Basic"})
        return credentials.username

    def require_node(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_auth),
        db: Session = Depends(get_db),
    ) -> AgentNode:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(status_code=401, detail="Node bearer token required")
        node = db.scalar(select(AgentNode).where(AgentNode.token_hash == _token_hash(credentials.credentials)))
        if node is None or node.disabled_at is not None:
            raise HTTPException(status_code=401, detail="Invalid or disabled node token")
        return node

    def serialize_node(node: AgentNode) -> dict[str, Any]:
        online_window = int(os.getenv("NODE_ONLINE_WINDOW_SEC", "60"))
        seen_at = _aware_utc(node.last_seen_at)
        online = seen_at is not None and (utc_now() - seen_at).total_seconds() <= online_window
        return {
            "id": str(node.id), "node_name": node.node_name, "hostname": node.hostname,
            "status": "offline" if not online and node.status != "disabled" else node.status,
            "last_seen_at": seen_at.isoformat() if seen_at else None,
            "version": node.version, "capabilities": node.capabilities or {},
        }

    def configured_local_server_url() -> str | None:
        value = os.getenv("PUBLIC_LOCAL_URL", "").strip().rstrip("/")
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            return None
        return value

    def serialize_task(task: Task, include_steps: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": str(task.id), "node_id": str(task.node_id), "node_name": task.node.node_name,
            "source": task.source, "title": task.title, "status": task.status,
            "model_name": task.model_name, "created_at": task.created_at.isoformat(),
            "max_steps": task.max_steps or (task.task_metadata or {}).get("max_steps"),
            "started_at": task.started_at.isoformat() if task.started_at else None,
            "finished_at": task.finished_at.isoformat() if task.finished_at else None,
            "duration_sec": task.duration_sec, "summary": task.summary,
            "stop_requested": task.stop_requested_at is not None,
            "attachments": task.attachments or [],
        }
        if include_steps:
            data["steps"] = [{
                "id": str(step.id), "step_num": step.step_num, "timestamp": step.timestamp.isoformat(),
                "model_commentary": step.model_commentary, "tool_name": step.tool_name,
                "tool_args": step.tool_args or {}, "tool_result": step.tool_result,
                "step_duration_sec": step.step_duration_sec,
                "screenshot_url": f"/api/tasks/{task.id}/steps/{step.step_num}/screenshot" if step.screenshot_path else None,
                "attachments": step.attachments or [],
            } for step in task.steps]
        return data

    @app.get("/", response_class=HTMLResponse)
    def index(_: str = Depends(require_admin)) -> FileResponse:
        return FileResponse(PROJECT_ROOT / "visual_driver" / "templates" / "index.html", media_type="text/html")

    @app.get("/api/health")
    def health(db: Session = Depends(get_db)) -> dict[str, str]:
        try:
            db.execute(text("SELECT 1"))
            return {"status": "ok", "database": "connected"}
        except SQLAlchemyError:
            logger.exception("Database health check failed")
            return {"status": "degraded", "database": "unavailable"}

    @app.post("/api/attachments/upload")
    async def upload_attachments(files: list[UploadFile] = File(...),
                                 _: str = Depends(require_admin)) -> dict[str, Any]:
        if not files or len(files) > MAX_ATTACHMENTS:
            raise HTTPException(status_code=422, detail=f"Можно загрузить от 1 до {MAX_ATTACHMENTS} изображений")
        attachment_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = []
        for upload in files:
            if upload.content_type not in {"image/png", "image/jpeg", "image/webp"}:
                raise HTTPException(status_code=415, detail="Поддерживаются PNG, JPEG и WebP")
            raw = await upload.read(MAX_ATTACHMENT_BYTES + 1)
            if len(raw) > MAX_ATTACHMENT_BYTES:
                raise HTTPException(status_code=413, detail="Изображение превышает 10 МБ")
            try:
                with Image.open(BytesIO(raw)) as source:
                    actual_format = source.format
                    source.verify()
                format_info = {"PNG": ("image/png", ".png"), "JPEG": ("image/jpeg", ".jpg"),
                               "WEBP": ("image/webp", ".webp")}.get(actual_format)
                if format_info is None or format_info[0] != upload.content_type:
                    raise ValueError("Content type mismatch")
                with Image.open(BytesIO(raw)) as source:
                    image = source.convert("RGBA" if actual_format == "PNG" else "RGB")
                    image.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                    output = BytesIO()
                    image.save(output, format=actual_format, optimize=True)
            except Exception as exc:
                raise HTTPException(status_code=415, detail="Файл не является корректным PNG, JPEG или WebP") from exc
            file_id = str(uuid.uuid4())
            filename = Path(upload.filename or "image" + format_info[1]).name[:255]
            target = attachment_root / f"{file_id}{format_info[1]}"
            target.write_bytes(output.getvalue())
            os.chmod(target, 0o600)
            result.append({"id": file_id, "filename": filename, "url": f"/api/attachments/{file_id}",
                           "path": f"data/attachments/{target.name}"})
        return {"files": result}

    @app.get("/api/attachments/{file_id}")
    def get_attachment(file_id: uuid.UUID, _: str = Depends(require_admin)) -> FileResponse:
        matches = list(attachment_root.glob(f"{file_id}.*"))
        if not matches or not matches[0].is_file():
            raise HTTPException(status_code=404, detail="Изображение не найдено")
        return FileResponse(matches[0])

    def validate_attachments(attachments: list[dict[str, Any]]) -> list[dict[str, str]]:
        validated = []
        for item in attachments:
            try:
                file_id = uuid.UUID(str(item["id"]))
            except (KeyError, ValueError, TypeError) as exc:
                raise HTTPException(status_code=422, detail="Некорректное вложение") from exc
            matches = list(attachment_root.glob(f"{file_id}.*"))
            if not matches or item.get("url") != f"/api/attachments/{file_id}":
                raise HTTPException(status_code=422, detail="Загруженное изображение не найдено")
            validated.append({"id": str(file_id), "filename": str(item.get("filename", "image"))[:255],
                              "url": f"/api/attachments/{file_id}", "path": f"data/attachments/{matches[0].name}"})
        return validated

    @app.get("/api/nodes")
    def list_nodes(_: str = Depends(require_admin), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
        nodes = db.scalars(select(AgentNode).order_by(AgentNode.node_name)).all()
        return [serialize_node(node) for node in nodes]

    @app.post("/api/nodes", status_code=201)
    def create_node(payload: NodeCreate, _: str = Depends(require_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
        if db.scalar(select(AgentNode.id).where(AgentNode.node_name == payload.node_name)):
            raise HTTPException(status_code=409, detail="Узел с таким именем уже зарегистрирован")
        token = secrets.token_urlsafe(32)
        node = AgentNode(node_name=payload.node_name, token_hash=_token_hash(token), status="offline")
        db.add(node)
        db.commit()
        return {"id": str(node.id), "node_name": node.node_name, "token": token,
                "public_local_url": configured_local_server_url(),
                "warning": "Save this token now; it is not retrievable later."}

    @app.post("/api/nodes/{node_id}/token")
    def rotate_node_token(node_id: uuid.UUID, _: str = Depends(require_admin),
                          db: Session = Depends(get_db)) -> dict[str, Any]:
        node = db.get(AgentNode, node_id)
        if node is None or node.disabled_at is not None:
            raise HTTPException(status_code=404, detail="Узел не найден или отключен")
        token = secrets.token_urlsafe(32)
        node.token_hash = _token_hash(token)
        db.commit()
        return {"node_name": node.node_name, "token": token,
                "public_local_url": configured_local_server_url()}

    @app.get("/api/settings")
    def get_server_settings(_: str = Depends(require_admin)) -> dict[str, Any]:
        return {
            "model_name": os.getenv("MODEL_NAME", "gemini-3.5-flash-lite"),
            "fallback_model_name": os.getenv("FALLBACK_MODEL_NAME", ""),
            "openai_base_url": os.getenv(
                "OPENAI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"
            ),
            "api_key_configured": bool(load_api_key()),
            "max_steps": int(os.getenv("MAX_STEPS", "200")),
        }

    @app.put("/api/settings")
    def update_server_settings(payload: ServerSettingsUpdate, _: str = Depends(require_admin)) -> dict[str, Any]:
        model_name = payload.model_name.strip()
        fallback_model_name = payload.fallback_model_name.strip()
        base_url = payload.openai_base_url.strip()
        if any(char in model_name + fallback_model_name + base_url for char in "\r\n\x00"):
            raise HTTPException(status_code=422, detail="Настройки не должны содержать перевод строки")
        parsed_base_url = urlsplit(base_url)
        if parsed_base_url.scheme not in {"http", "https"} or not parsed_base_url.netloc:
            raise HTTPException(status_code=422, detail="OPENAI_BASE_URL должен быть HTTP(S) URL")
        env_path = PROJECT_ROOT / ".env"
        key_path = PROJECT_ROOT / "api.key"
        with settings_lock:
            try:
                write_dotenv_setting(env_path, "MODEL_NAME", model_name)
                write_dotenv_setting(env_path, "FALLBACK_MODEL_NAME", fallback_model_name)
                write_dotenv_setting(env_path, "OPENAI_BASE_URL", base_url)
                write_dotenv_setting(env_path, "MAX_STEPS", str(payload.max_steps))
                os.environ["MODEL_NAME"] = model_name
                os.environ["FALLBACK_MODEL_NAME"] = fallback_model_name
                os.environ["OPENAI_BASE_URL"] = base_url
                os.environ["MAX_STEPS"] = str(payload.max_steps)
                if payload.api_key and payload.api_key.strip():
                    descriptor = os.open(key_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                    with os.fdopen(descriptor, "w", encoding="utf-8") as key_file:
                        key_file.write(payload.api_key.strip() + "\n")
                    os.chmod(key_path, 0o600)
            except OSError as exc:
                logger.exception("Could not save server model settings")
                raise HTTPException(status_code=500, detail="Не удалось сохранить настройки сервера") from exc
        return get_server_settings()

    def authorized_bundle_node(token: str, db: Session, node_name: str | None = None) -> AgentNode:
        if not token:
            raise HTTPException(status_code=401, detail="Не указан токен узла")
        node = db.scalar(select(AgentNode).where(AgentNode.token_hash == _token_hash(token)))
        if node is None or node.disabled_at is not None or (node_name is not None and node.node_name != node_name):
            raise HTTPException(status_code=403, detail="Недействительный токен узла")
        return node

    @app.get("/api/bundle/node.tar.gz")
    def node_bundle(token: str = Query(...), db: Session = Depends(get_db)) -> Response:
        authorized_bundle_node(token, db)
        required_files = [
            "visual_driver/__init__.py", "visual_driver/driver.py", "visual_driver/agent_worker.py",
            "visual_driver/schemas.py", "visual_driver/utils.py", "visual_driver/exceptions.py",
            "requirements.node.txt",
        ]
        optional_files = ["start.sh"]
        archive = BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
            for name in required_files + optional_files:
                source = PROJECT_ROOT / name
                if not source.is_file():
                    if name in optional_files:
                        logger.warning("Пропускаю необязательный файл node bundle: %s", name)
                        continue
                    logger.error("Не найден обязательный файл node bundle: %s", source)
                    raise HTTPException(
                        status_code=503,
                        detail=f"Node bundle недоступен: на сервере отсутствует обязательный файл {name}",
                    )
                content = source.read_bytes()
                info = tarfile.TarInfo(name)
                info.size = len(content)
                info.mode = 0o755 if name == "start.sh" else 0o644
                bundle.addfile(info, BytesIO(content))
        return Response(
            archive.getvalue(), media_type="application/gzip",
            headers={"Content-Disposition": 'attachment; filename="visual-driver-node.tar.gz"'},
        )

    @app.get("/install/{node_name}", response_class=PlainTextResponse)
    def node_installer(node_name: str, request: Request, token: str = Query(...),
                       db: Session = Depends(get_db)) -> PlainTextResponse:
        node = authorized_bundle_node(token, db, node_name)
        host = request.headers.get("host", "")
        if not host or not re.fullmatch(r"[A-Za-z0-9.:[\]-]{1,255}", host):
            raise HTTPException(status_code=400, detail="Некорректный Host для установочной ссылки")
        scheme = request.url.scheme if request.url.scheme in {"http", "https"} else "http"
        server_url = f"{scheme}://{host}"
        script = '''#!/usr/bin/env bash
set -euo pipefail

SERVER_URL=@@SERVER_URL@@
NODE_NAME=@@NODE_NAME@@
NODE_TOKEN=@@NODE_TOKEN@@

if [[ "$(id -u)" -eq 0 ]]; then
    echo "Запустите установщик от обычного пользователя, не через sudo." >&2
    exit 1
fi
sudo apt-get update
sudo apt-get install -y python3-venv python3-tk python3-dev scrot xclip xsel wmctrl xdotool curl

NODE_DIR="$HOME/visual_driver_node"
mkdir -p "$NODE_DIR"
curl -fsSL "${SERVER_URL}/api/bundle/node.tar.gz?token=${NODE_TOKEN}" | tar -xz -C "$NODE_DIR"
python3 -m venv "$NODE_DIR/.venv"
"$NODE_DIR/.venv/bin/pip" install --upgrade pip
"$NODE_DIR/.venv/bin/pip" install -r "$NODE_DIR/requirements.node.txt"

SESSION_DISPLAY="${DISPLAY:-}"
if [[ -z "$SESSION_DISPLAY" && -n "${XDG_SESSION_ID:-}" ]]; then
    SESSION_DISPLAY="$(loginctl show-session "$XDG_SESSION_ID" -p Display --value 2>/dev/null || true)"
fi
SESSION_DISPLAY="${SESSION_DISPLAY:-:0}"
SESSION_XAUTHORITY="${XAUTHORITY:-}"
if [[ -z "$SESSION_XAUTHORITY" ]]; then
    for candidate in "$HOME/.Xauthority" "/run/user/$UID/gdm/Xauthority"; do
        if [[ -r "$candidate" ]]; then SESSION_XAUTHORITY="$candidate"; break; fi
    done
fi
SESSION_XAUTHORITY="${SESSION_XAUTHORITY:-$HOME/.Xauthority}"

printf 'SERVER_URL="%s"\\nNODE_NAME="%s"\\nAGENT_NODE_NAME="%s"\\nAGENT_NODE_TOKEN="%s"\\nDISPLAY="%s"\\nXAUTHORITY="%s"\\n' \\
    "$SERVER_URL" "$NODE_NAME" "$NODE_NAME" "$NODE_TOKEN" "$SESSION_DISPLAY" "$SESSION_XAUTHORITY" \\
    > "$NODE_DIR/.env.node"
chmod 600 "$NODE_DIR/.env.node"

mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/visual-driver-node.service" <<'UNIT'
[Unit]
Description=Visual Driver GUI Node
After=graphical-session.target

[Service]
EnvironmentFile=%h/visual_driver_node/.env.node
WorkingDirectory=%h/visual_driver_node
ExecStart=%h/visual_driver_node/.venv/bin/python3 -m visual_driver.agent_worker
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now visual-driver-node.service
sudo loginctl enable-linger "$USER" 2>/dev/null || true
systemctl --user status visual-driver-node.service --no-pager || true
echo "Логи: journalctl --user -u visual-driver-node -f"
'''
        script = script.replace("@@SERVER_URL@@", shlex.quote(server_url))
        script = script.replace("@@NODE_NAME@@", shlex.quote(node.node_name))
        script = script.replace("@@NODE_TOKEN@@", shlex.quote(token))
        return PlainTextResponse(script, media_type="text/x-shellscript")

    @app.get("/api/node/poll")
    def poll_node_task(node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, Any] | None:
        db.execute(select(AgentNode.id).where(AgentNode.id == node.id).with_for_update())
        now = utc_now()
        node.last_seen_at = now
        running = db.scalar(select(Task).where(
            Task.node_id == node.id, Task.status == "running"
        ).order_by(Task.created_at).with_for_update().limit(1))
        if running is not None and running.lease_expires_at is not None and running.lease_expires_at > now:
            running.lease_expires_at = now + timedelta(seconds=300)
            node.status = "busy"
            db.commit()
            metadata = running.task_metadata or {}
            return {"id": str(running.id), "title": running.title,
                    "max_steps": int(metadata.get("max_steps", 20)),
                    "operation": metadata.get("operation"), "x": metadata.get("x"), "y": metadata.get("y")}
        if running is not None:
            running.status = "queued"
            running.started_at = None
            running.lease_expires_at = None
            running.summary = "Requeued after node lease expired"
        task = db.scalar(select(Task).where(
            Task.node_id == node.id, Task.status == "queued"
        ).order_by(Task.created_at).with_for_update(skip_locked=True).limit(1))
        if task is None:
            node.status = "online"
            db.commit()
            return None
        task.status = "running"
        task.started_at = now
        task.lease_expires_at = now + timedelta(seconds=300)
        node.status = "busy"
        metadata = dict(task.task_metadata or {})
        server_agent = dict(metadata.get("server_agent") or {})
        server_agent.setdefault("messages", [])
        server_agent.setdefault("step_num", 0)
        server_agent.setdefault("round_step_num", server_agent["step_num"])
        server_agent.setdefault("round_start_step", server_agent["step_num"] + 1)
        metadata["server_agent"] = server_agent
        task.task_metadata = metadata
        db.commit()
        return {"id": str(task.id), "title": task.title,
                "max_steps": int(metadata.get("max_steps", 20)),
                "operation": metadata.get("operation"), "x": metadata.get("x"), "y": metadata.get("y")}

    @app.post("/api/node/tasks/{task_id}/decide")
    def decide_node_action(task_id: uuid.UUID, payload: NodeDecisionRequest,
                           node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, Any]:
        task = db.get(Task, task_id)
        if task is None or task.node_id != node.id:
            raise HTTPException(status_code=404, detail="Задача не найдена для этого узла")
        metadata = dict(task.task_metadata or {})
        state = dict(metadata.get("server_agent") or {"messages": [], "step_num": 0})
        state.setdefault("round_step_num", state.get("step_num", 0))
        if task.status in {"completed", "stopped", "error"}:
            return {"action_type": "task_stopped" if task.status == "stopped" else "task_error",
                    "summary": task.summary or task.status}
        if task.status != "running":
            raise HTTPException(status_code=409, detail="Узел должен сначала получить задачу через poll")
        if task.stop_requested_at is not None:
            task.status = "stopped"
            task.finished_at = utc_now()
            task.lease_expires_at = None
            task.summary = "Остановлено администратором"
            state["last_request_id"] = payload.request_id
            state["last_response"] = {"action_type": "task_stopped", "summary": task.summary}
            metadata["server_agent"] = state
            task.task_metadata = metadata
            db.commit()
            return state["last_response"]
        if state.get("last_request_id") == payload.request_id and state.get("last_response"):
            return state["last_response"]
        max_steps = int(task.max_steps or metadata.get("max_steps") or os.getenv("MAX_STEPS", "200"))
        round_step_num = int(state.get("round_step_num", 0)) + 1
        if int(state.get("round_step_num", 0)) >= max_steps:
            response_data = {"action_type": "task_error",
                             "summary": f"Достигнут лимит шагов ({max_steps}) без подтверждения завершения"}
            task.status = "error"
            task.summary = response_data["summary"]
            task.finished_at = utc_now()
            task.lease_expires_at = None
            state.update({"last_request_id": payload.request_id, "last_response": response_data})
            metadata["server_agent"] = state
            task.task_metadata = metadata
            db.commit()
            return response_data

        try:
            image_bytes = base64.b64decode(payload.base64_image, validate=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Некорректное base64-изображение") from exc
        if len(image_bytes) > MAX_SCREENSHOT_BYTES:
            raise HTTPException(status_code=413, detail="Скриншот превышает допустимый размер")
        if not image_bytes.startswith(b"\xff\xd8\xff"):
            raise HTTPException(status_code=415, detail="Поддерживаются только JPEG-скриншоты")

        step_num = int(state.get("step_num", 0)) + 1
        previous_steps = db.scalars(select(TaskStep).where(
            TaskStep.task_id == task.id, TaskStep.step_num < step_num
        ).order_by(TaskStep.step_num)).all()
        step = db.scalar(select(TaskStep).where(
            TaskStep.task_id == task.id, TaskStep.step_num == step_num
        ))
        if step is None:
            step = TaskStep(task_id=task.id, step_num=step_num)
            db.add(step)
        relative = Path(str(node.id)) / str(task.id) / f"step_{step_num}.jpg"
        target = (artifact_root / relative).resolve()
        if artifact_root not in target.parents:
            raise HTTPException(status_code=400, detail="Некорректный путь скриншота")
        for directory in (artifact_root, artifact_root / str(node.id), target.parent):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)
        descriptor = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(image_bytes)
        step.screenshot_path = relative.as_posix()
        artifact = db.scalar(select(Artifact).where(
            Artifact.task_id == task.id, Artifact.step_num == step_num
        ))
        if artifact is None:
            db.add(Artifact(
                task_id=task.id, node_id=node.id, step_num=step_num,
                storage_key=relative.as_posix(), size_bytes=len(image_bytes),
                sha256=hashlib.sha256(image_bytes).hexdigest(),
            ))
        else:
            artifact.storage_key = relative.as_posix()
            artifact.size_bytes = len(image_bytes)
            artifact.sha256 = hashlib.sha256(image_bytes).hexdigest()

        base_url = os.getenv("OPENAI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
        api_key = load_api_key()
        if not api_key:
            response_data = {"action_type": "task_error", "summary": "На сервере не настроен API_KEY модели"}
            task.status = "error"
            task.summary = response_data["summary"]
            task.finished_at = utc_now()
            task.lease_expires_at = None
            state.update({"step_num": step_num, "round_step_num": round_step_num,
                          "last_request_id": payload.request_id,
                          "last_response": response_data})
            metadata["server_agent"] = state
            task.task_metadata = metadata
            db.commit()
            return response_data

        messages = list(state.get("messages") or [])
        if not messages:
            messages = [{"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": task.title}]
        for message in messages:
            content = message.get("content")
            if message.get("role") != "user" or not isinstance(content, list):
                continue
            cleaned = []
            skip_image = False
            for part in content:
                if skip_image and isinstance(part, dict) and part.get("type") == "image_url":
                    skip_image = False
                    continue
                skip_image = False
                if isinstance(part, dict) and part.get("type") == "text" and str(part.get("text", "")).startswith(
                    "Референсное изображение от пользователя (пример целевого элемента/интерфейса):"
                ):
                    skip_image = True
                    continue
                cleaned.append(part)
            message["content"] = cleaned
        pending_call_id = state.get("pending_call_id")
        if pending_call_id:
            previous_result = payload.last_tool_result
            if previous_result is None:
                previous_result = state.get("last_tool_result", {"error": "Узел не вернул результат действия"})
            warning = state.get("next_warning")
            if warning and isinstance(previous_result, dict):
                previous_result = {**previous_result, "warning": warning}
            messages.append({
                "role": "tool", "tool_call_id": pending_call_id,
                "content": json.dumps(previous_result, ensure_ascii=False, default=str),
            })
        model = os.getenv("MODEL_NAME", "gemini-3.5-flash-lite")
        is_gemini = "googleapis.com" in base_url.lower()
        is_ollama = _uses_ollama(base_url, model)
        image_url: dict[str, str] = {"url": f"data:image/jpeg;base64,{payload.base64_image}"}
        if not is_gemini and not is_ollama:
            image_url["detail"] = "high"
        image_parts: list[dict[str, Any]] = []
        dimensions = payload.resolution
        previous_actions = [step for step in previous_steps if step.tool_name != "rate_limit_wait"]
        previous_step = previous_actions[-1] if previous_actions else None
        history_text = _task_step_history(previous_steps)
        image_parts.append({"type": "text", "text": history_text})
        image_parts.append({"type": "text", "text": f"Сейчас шаг {step_num}. Учти историю и результат каждого действия; выбери следующее действие, не повторяй без причины уже выполненные клики."})
        reference_attachments = list(task.attachments or [])
        latest_followup = next((item for item in reversed(previous_steps)
                                if item.tool_name == "user_followup"), None)
        if latest_followup:
            reference_attachments.extend(latest_followup.attachments or [])
        for attachment in reference_attachments:
            stored_path = (attachment_root / Path(str(attachment.get("path", "")).replace("\\", "/")).name).resolve()
            if attachment_root not in stored_path.parents:
                continue
            try:
                reference_bytes = stored_path.read_bytes()
            except OSError:
                logger.warning("Не найден пользовательский референс %s", stored_path)
                continue
            mime_type = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}.get(
                stored_path.suffix.lower(), "image/jpeg"
            )
            image_parts.extend([
                {"type": "text", "text": "Референсное изображение от пользователя (пример целевого элемента/интерфейса):"},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{base64.b64encode(reference_bytes).decode('ascii')}"}},
            ])
        stagnant_click_streak, stagnant_click_args = _two_clicks_stagnant(
            previous_steps, image_bytes, artifact_root
        )
        if stagnant_click_streak and stagnant_click_args:
            image_parts.append({"type": "text", "text": (
                f"Подсказка: Два клика подряд в область ({stagnant_click_args['x']}, "
                f"{stagnant_click_args['y']}) не изменили интерфейс. Проверь: если ты уже нажал "
                "финальную кнопку (например, «Отправить»), возможно, действие уже выполнилось в фоне; "
                "если кнопка не нажимается — попробуй сдвинуть клик на 15–20 единиц или нажать Enter."
            )})
        try:
            annotated_image = _annotate_previous_click(image_bytes, previous_step)
        except Exception as exc:
            logger.warning("Не удалось отметить предыдущий клик на скриншоте: %s", exc)
            annotated_image = image_bytes
        try:
            vlm_image = _compress_screenshot(annotated_image)
        except Exception as exc:
            logger.warning("Не удалось сжать скриншот для VLM: %s", exc)
            vlm_image = annotated_image
        image_url["url"] = f"data:image/jpeg;base64,{base64.b64encode(vlm_image).decode('ascii')}"
        image_parts.append({"type": "text", "text": (
            f"Текущий скриншот экрана узла: шаг {step_num}. Разрешение: "
            f"{dimensions.get('width', '?')}x{dimensions.get('height', '?')}."
        )})
        if payload.windows:
            image_parts.append({"type": "text", "text": "Открытые окна: " + "\n".join(payload.windows)})
        image_parts.append({"type": "image_url", "image_url": image_url})
        messages.append({"role": "user", "content": image_parts})
        trim_old_images(messages, keep=1)
        _trim_previous_step_summaries(messages)
        task.lease_expires_at = utc_now() + timedelta(seconds=300)
        node.status = "busy"
        node.last_seen_at = utc_now()
        db.commit()
        completion_request: dict[str, Any] = {
            "model": model, "messages": messages,
            "tools": get_openai_tools(for_gemini=is_gemini or is_ollama),
            "tool_choice": "auto" if is_gemini else "required",
        }
        if not is_gemini:
            completion_request["parallel_tool_calls"] = False
        http_client: httpx.Client | None = None
        try:
            request_timeout = 180.0 if is_ollama else 90.0
            http_client = httpx.Client(
                proxy=_configured_vlm_proxy(),
                timeout=httpx.Timeout(request_timeout, connect=10.0),
            )
            client = OpenAI(api_key=api_key, base_url=base_url,
                            timeout=request_timeout, http_client=http_client)
            rejected_clicks = 0
            wait_notices: list[str] = []
            rate_limit_retries = 0
            transient_retries = 0
            fallback_model_name = os.getenv("FALLBACK_MODEL_NAME", "").strip()
            fallback_attempted = False
            retry_delays = (3, 5, 8, 12, 15, 20, 25, 30, 40, 50)
            while True:
                while True:
                    completion_request["messages"] = messages
                    try:
                        completion = _create_completion(client, completion_request)
                        break
                    except Exception as api_error:
                        status_code = _model_status_code(api_error)
                        if status_code == 429 and rate_limit_retries < 2:
                            rate_limit_retries += 1
                            wait_seconds = min(90.0, _rate_limit_retry_seconds(api_error))
                            notice = (
                                f"Превышена квота токенов API. Ожидание сброса лимита: "
                                f"{wait_seconds:g} сек. (повтор {rate_limit_retries}/2)."
                            )
                            wait_notices.append(notice)
                            logger.warning("Задача %s: %s", task_id, notice)
                            step.tool_name = "rate_limit_wait"
                            step.model_commentary = "\n".join(wait_notices)
                            step.tool_result = step.model_commentary
                            task.lease_expires_at = utc_now() + timedelta(seconds=max(300, wait_seconds + 120))
                            db.commit()
                            time.sleep(wait_seconds)
                            continue
                        if _is_transient_vlm_error(api_error) and transient_retries < len(retry_delays):
                            wait_seconds = retry_delays[transient_retries]
                            retry_number = transient_retries + 1
                            transient_retries += 1
                            status_label = f"HTTP {status_code}" if status_code else "обрыв соединения"
                            notice = (
                                f"Попытка {retry_number}/10: сервер модели занят ({status_label}), "
                                f"повтор через {wait_seconds} сек..."
                            )
                            logger.warning("Задача %s: %s", task_id, notice)
                            step.tool_name = "api_retry_wait"
                            step.model_commentary = notice
                            step.tool_result = notice
                            task.lease_expires_at = utc_now() + timedelta(seconds=max(300, wait_seconds + 120))
                            db.commit()
                            time.sleep(wait_seconds)
                            step_num += 1
                            step = TaskStep(task_id=task.id, step_num=step_num)
                            db.add(step)
                            continue
                        if (_is_transient_vlm_error(api_error) and not fallback_attempted
                                and fallback_model_name and fallback_model_name != model):
                            fallback_attempted = True
                            model = fallback_model_name
                            completion_request["model"] = model
                            notice = (
                                f"Основная модель исчерпала 10 повторов; переключаю текущий шаг "
                                f"на резервную модель {model}."
                            )
                            logger.warning("Задача %s: %s", task_id, notice)
                            step.tool_name = "api_fallback"
                            step.model_commentary = notice
                            step.tool_result = notice
                            db.commit()
                            step_num += 1
                            step = TaskStep(task_id=task.id, step_num=step_num)
                            db.add(step)
                            continue
                        raise
                model_message = completion.choices[0].message
                db.refresh(task)
                if task.stop_requested_at is not None:
                    task.status = "stopped"
                    task.summary = "Остановлено администратором во время запроса к модели"
                    task.finished_at = utc_now()
                    task.lease_expires_at = None
                    response_data = {"action_type": "task_stopped", "summary": task.summary}
                    state.update({"step_num": step_num, "round_step_num": round_step_num,
                                  "last_request_id": payload.request_id,
                                  "last_response": response_data})
                    metadata["server_agent"] = state
                    task.task_metadata = metadata
                    db.commit()
                    return response_data
                if wait_notices:
                    step_num += 1
                    step = TaskStep(task_id=task.id, step_num=step_num)
                    db.add(step)
                if model_message.content:
                    commentary = "\n".join([*wait_notices, model_message.content])
                    step.model_commentary = commentary[:10000]
                if not model_message.tool_calls:
                    raise ValueError("Модель не вернула действие")
                call = model_message.tool_calls[0]
                messages.append({"role": "assistant", "tool_calls": [call.model_dump(exclude_none=True)]})
                action = parse_action(call.function.name, call.function.arguments)
                if not _repeats_recent_click(action, previous_steps, stagnant_click_streak):
                    break
                rejected_clicks += 1
                rejection = (
                    "Действие не выполнено: этот клик почти совпадает с двумя предыдущими кликами подряд. "
                    "Нельзя отправлять его на узел. Выбери другое действие или координаты, отличающиеся не менее чем на 10."
                )
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps({"error": rejection}, ensure_ascii=False)})
                messages.append({"role": "user", "content": rejection})
                if rejected_clicks >= 3:
                    raise ValueError("VLM трижды выбрала запрещенный повтор клика; действие не отправлено на узел")
        except Exception as exc:
            logger.exception("Central model decision failed for task %s", task_id)
            summary = f"Ошибка серверного VLM: {_model_error_detail(exc)}"
            provider_body = _model_error_body(exc)
            if provider_body and provider_body not in summary:
                summary += f"\nОтвет API: {provider_body}"
            summary = summary[:30000]
            task.status = "error"
            task.summary = summary
            task.finished_at = utc_now()
            task.lease_expires_at = None
            if step.tool_name == "rate_limit_wait":
                step.tool_result = f"{step.tool_result or ''}\nОшибка после повторов: {summary}"[:30000]
            else:
                step.tool_name = "server_error"
                step.tool_result = summary
            response_data = {"action_type": "task_error", "summary": summary}
            state.update({"messages": messages, "step_num": step_num, "round_step_num": round_step_num,
                          "last_request_id": payload.request_id, "last_response": response_data})
            metadata["server_agent"] = state
            task.task_metadata = metadata
            db.commit()
            return response_data
        finally:
            if http_client is not None:
                http_client.close()

        action_type = action.action
        arguments = action.model_dump(exclude={"action"})
        step.tool_name = action_type
        step.tool_args = ({**arguments, "text": "[REDACTED]", "text_length": len(arguments["text"])}
                          if action_type == "type_text" else arguments)
        response_data = {"action_type": action_type, "arguments": arguments,
                         "step_num": step_num}
        if isinstance(action, TaskCompleted):
            response_data["summary"] = action.summary
            task.status = "completed"
            task.summary = action.summary
            task.finished_at = utc_now()
            task.lease_expires_at = None
            step.tool_result = json.dumps({"completed": True, "summary": action.summary}, ensure_ascii=False)
        else:
            signature = _action_signature(action_type, arguments)
            previous_signature, repeat_count = _update_repeat_counter(
                signature, state.get("last_action_signature"), int(state.get("repeat_count", 0))
            )
            click_count = int(state.get("consecutive_click_count", 0)) + 1 if action_type == "click" else 0
            warning = None
            if repeat_count >= 3:
                warning = "Повторяется одинаковое действие без изменения экрана. Смените стратегию."
            elif click_count >= 3:
                warning = "Выполнено несколько кликов подряд; проверьте открытые окна и фокус."
            state.update({"pending_call_id": call.id, "last_action_signature": previous_signature,
                          "repeat_count": repeat_count, "consecutive_click_count": click_count,
                          "next_warning": warning})
        state.update({"messages": messages, "step_num": step_num, "round_step_num": round_step_num,
                      "last_request_id": payload.request_id, "last_response": response_data})
        metadata["server_agent"] = state
        task.task_metadata = metadata
        task.model_name = model
        task.lease_expires_at = utc_now() + timedelta(seconds=300)
        task.node.last_seen_at = utc_now()
        db.commit()
        return response_data

    @app.post("/api/node/tasks/{task_id}/result")
    def record_node_action_result(task_id: uuid.UUID, payload: NodeActionResult,
                                  node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, bool]:
        task = db.get(Task, task_id)
        if task is None or task.node_id != node.id or task.status != "running":
            raise HTTPException(status_code=404, detail="Активная задача не найдена для этого узла")
        step = db.scalar(select(TaskStep).where(
            TaskStep.task_id == task.id, TaskStep.step_num == payload.step_num
        ))
        if step is None or step.tool_name != payload.action_type:
            raise HTTPException(status_code=409, detail="Результат не соответствует сохраненному действию")
        result = payload.result
        step.tool_result = json.dumps(result, ensure_ascii=False, default=str)[:30000]
        metadata = dict(task.task_metadata or {})
        state = dict(metadata.get("server_agent") or {})
        state["last_tool_result"] = result
        metadata["server_agent"] = state
        task.task_metadata = metadata
        task.lease_expires_at = utc_now() + timedelta(seconds=300)
        node.last_seen_at = utc_now()
        db.commit()
        return {"accepted": True}

    @app.post("/api/node/tasks/{task_id}/complete")
    def complete_node_task(task_id: uuid.UUID, payload: TaskFinish,
                            node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, str]:
        task = db.get(Task, task_id)
        if task is None or task.node_id != node.id:
            raise HTTPException(status_code=404, detail="Задача не найдена для этого узла")
        if task.status in {"completed", "stopped", "error"}:
            return {"status": task.status}
        task.status = payload.status
        task.summary = payload.summary
        task.finished_at = utc_now()
        if task.started_at:
            task.duration_sec = max(0.0, (task.finished_at - _aware_utc(task.started_at)).total_seconds())
        task.lease_expires_at = None
        node.status = "online"
        node.last_seen_at = utc_now()
        db.commit()
        return {"status": task.status}

    @app.post("/api/agents/register")
    def register_node(payload: NodeRegistration, node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, Any]:
        if node.node_name != payload.node_name:
            raise HTTPException(status_code=403, detail="Token is not registered for this node name")
        node.hostname = payload.hostname
        node.version = payload.version
        node.capabilities = payload.capabilities
        node.status = "online"
        node.last_seen_at = utc_now()
        db.commit()
        return serialize_node(node)

    @app.post("/api/agents/heartbeat")
    def heartbeat(node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, str]:
        node.last_seen_at = utc_now()
        if node.status != "busy":
            node.status = "online"
        db.commit()
        return {"status": node.status}

    @app.get("/api/agent/jobs/next")
    def claim_job(node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, Any] | None:
        # Serialize claims per physical desktop, even if two worker processes share a token.
        db.execute(select(AgentNode.id).where(AgentNode.id == node.id).with_for_update())
        node.last_seen_at = utc_now()
        stale_jobs = db.scalars(select(Task).where(
            Task.node_id == node.id, Task.status == "running",
            Task.lease_expires_at < utc_now(),
        )).all()
        for stale_task in stale_jobs:
            stale_task.status = "queued"
            stale_task.started_at = None
            stale_task.lease_expires_at = None
            stale_task.summary = "Requeued after worker lease expired"
        active = db.scalar(select(Task.id).where(Task.node_id == node.id, Task.status == "running").limit(1))
        if active:
            node.status = "busy"
            db.commit()
            return None
        statement = (
            select(Task).where(Task.node_id == node.id, Task.status == "queued")
            .order_by(Task.created_at).with_for_update(skip_locked=True).limit(1)
        )
        task = db.scalar(statement)
        if task is None:
            node.status = "online"
            db.commit()
            return None
        task.status = "running"
        task.started_at = utc_now()
        task.lease_expires_at = utc_now() + timedelta(seconds=120)
        node.status = "busy"
        db.commit()
        metadata = task.task_metadata or {}
        return {"id": str(task.id), "title": task.title, "source": task.source,
                "max_steps": int(metadata.get("max_steps", 20)), "operation": metadata.get("operation"),
                "x": metadata.get("x"), "y": metadata.get("y")}

    @app.get("/api/agent/jobs/{task_id}/stop")
    def job_stop_status(task_id: uuid.UUID, node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, bool]:
        task = db.get(Task, task_id)
        if task is None or task.node_id != node.id:
            raise HTTPException(status_code=404, detail="Task not found")
        node.last_seen_at = utc_now()
        task.lease_expires_at = utc_now() + timedelta(seconds=120)
        db.commit()
        return {"stop_requested": task.stop_requested_at is not None}

    @app.post("/api/agent/jobs/{task_id}/events", status_code=202)
    def record_step(task_id: uuid.UUID, payload: StepEvent, request: Request,
                    node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, Any]:
        task = db.get(Task, task_id)
        if task is None or task.node_id != node.id:
            raise HTTPException(status_code=404, detail="Task not found")
        step = db.scalar(select(TaskStep).where(TaskStep.task_id == task.id, TaskStep.step_num == payload.step_num))
        if step is None:
            step = TaskStep(task_id=task.id, step_num=payload.step_num)
            db.add(step)
        if payload.model_commentary is not None:
            step.model_commentary = payload.model_commentary
        if payload.tool_name is not None:
            step.tool_name = payload.tool_name
        if payload.tool_args is not None:
            step.tool_args = payload.tool_args
        if payload.tool_result is not None:
            step.tool_result = payload.tool_result
        if payload.step_duration_sec is not None:
            step.step_duration_sec = payload.step_duration_sec
        if payload.screenshot_base64:
            try:
                image_bytes = base64.b64decode(payload.screenshot_base64, validate=True)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid screenshot base64") from exc
            if len(image_bytes) > MAX_SCREENSHOT_BYTES:
                raise HTTPException(status_code=413, detail="Screenshot exceeds maximum allowed size")
            if not image_bytes.startswith(b"\xff\xd8\xff"):
                raise HTTPException(status_code=415, detail="Only JPEG screenshots are accepted")
            root = request.app.state.artifact_root
            relative = Path(str(node.id)) / str(task.id) / f"step_{payload.step_num}.jpg"
            target = (root / relative).resolve()
            if root not in target.parents:
                raise HTTPException(status_code=400, detail="Invalid artifact path")
            for directory in (root, root / str(node.id), target.parent):
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(directory, 0o700)
            file_descriptor = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(file_descriptor, "wb") as output:
                output.write(image_bytes)
            step.screenshot_path = relative.as_posix()
            artifact = db.scalar(select(Artifact).where(
                Artifact.task_id == task.id, Artifact.step_num == payload.step_num
            ))
            if artifact is None:
                artifact = Artifact(task_id=task.id, node_id=node.id, step_num=payload.step_num,
                                    storage_key=relative.as_posix(), size_bytes=len(image_bytes),
                                    sha256=hashlib.sha256(image_bytes).hexdigest())
                db.add(artifact)
            else:
                artifact.storage_key = relative.as_posix()
                artifact.size_bytes = len(image_bytes)
                artifact.sha256 = hashlib.sha256(image_bytes).hexdigest()
        task.lease_expires_at = utc_now() + timedelta(seconds=120)
        db.commit()
        return {"step_num": step.step_num, "event_type": payload.event_type, "accepted": True}

    @app.post("/api/agent/jobs/{task_id}/finish")
    def finish_job(task_id: uuid.UUID, payload: TaskFinish, node: AgentNode = Depends(require_node), db: Session = Depends(get_db)) -> dict[str, str]:
        task = db.get(Task, task_id)
        if task is None or task.node_id != node.id:
            raise HTTPException(status_code=404, detail="Task not found")
        task.status = payload.status
        task.summary = payload.summary
        task.model_name = payload.model_name
        task.finished_at = utc_now()
        if task.started_at:
            task.duration_sec = max(0.0, (task.finished_at - _aware_utc(task.started_at)).total_seconds())
        task.lease_expires_at = None
        node.status = "online"
        node.last_seen_at = utc_now()
        db.commit()
        return {"status": task.status}

    @app.post("/api/tasks", status_code=201)
    def create_task(payload: TaskCreate, username: str = Depends(require_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
        node = db.scalar(select(AgentNode).where(AgentNode.node_name == payload.node_name))
        if node is None or node.disabled_at is not None:
            raise HTTPException(status_code=404, detail="Selected node does not exist or is disabled")
        node_info = serialize_node(node)
        if node_info["status"] == "offline" and not _node_recently_active(node):
            raise HTTPException(status_code=409, detail="Selected node is offline")
        max_steps = payload.max_steps or int(os.getenv("MAX_STEPS", "200"))
        task = Task(node_id=node.id, source=payload.source, title=payload.title,
                    requested_by=username, max_steps=max_steps,
                    task_metadata={"max_steps": max_steps},
                    attachments=validate_attachments(payload.attachments))
        db.add(task)
        db.commit()
        db.refresh(task)
        return serialize_task(task)

    @app.get("/api/tasks")
    def list_tasks(_: str = Depends(require_admin), db: Session = Depends(get_db),
                   node_name: str | None = None, search: str | None = None,
                   limit: int = Query(default=100, ge=1, le=500)) -> list[dict[str, Any]]:
        query = select(Task).join(AgentNode).order_by(Task.created_at.desc()).limit(limit)
        if node_name:
            query = query.where(AgentNode.node_name == node_name)
        if search:
            query = query.where(Task.title.ilike(f"%{search}%"))
        return [serialize_task(task) for task in db.scalars(query).all()]

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: uuid.UUID, _: str = Depends(require_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
        task = db.get(Task, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return serialize_task(task, include_steps=True)

    @app.post("/api/tasks/{task_id}/followup", status_code=202)
    def followup_task(task_id: uuid.UUID, payload: TaskFollowup,
                      username: str = Depends(require_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
        task = db.get(Task, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        if task.status not in {"completed", "stopped", "error"}:
            raise HTTPException(status_code=409, detail="Продолжить можно только завершенную задачу")
        node = db.get(AgentNode, task.node_id)
        if node is None or node.disabled_at is not None:
            raise HTTPException(status_code=409, detail="Узел задачи отключен")
        if serialize_node(node)["status"] == "offline" and not _node_recently_active(node):
            raise HTTPException(status_code=409, detail="Узел задачи не в сети")

        metadata = dict(task.task_metadata or {})
        old_state = dict(metadata.get("server_agent") or {})
        old_steps = db.scalars(select(TaskStep).where(TaskStep.task_id == task.id)
                               .order_by(TaskStep.step_num)).all()

        def compact(value: Any, limit: int = 600) -> str:
            if value is None:
                return ""
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, default=str)
            return value[:limit]

        step_lines = []
        for step in old_steps[-60:]:
            if step.tool_name == "user_followup":
                step_lines.append(f"Уточнение пользователя: {compact(step.tool_result)}")
                continue
            details = compact(step.tool_args)
            result = compact(step.tool_result)
            commentary = compact(step.model_commentary, 300)
            line = f"Шаг {step.step_num}: {step.tool_name or 'без действия'}"
            if details:
                line += f"; параметры: {details}"
            if result:
                line += f"; результат: {result}"
            if commentary:
                line += f"; комментарий: {commentary}"
            step_lines.append(line)
        current_round = f"Предыдущий итог: {task.summary or task.status}."
        if step_lines:
            current_round += "\nВыполненные шаги:\n" + "\n".join(step_lines)
        round_summaries = list(metadata.get("round_summaries") or [])
        round_summaries.append(current_round[-12000:])
        round_summaries = round_summaries[-5:]
        history = "\n\n".join(round_summaries)[-16000:]
        followup_text = payload.message.strip()
        if not followup_text:
            raise HTTPException(status_code=422, detail="Введите уточнение к задаче")

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": task.title},
            {"role": "user", "content": (
                f"Краткий текстовый контекст предыдущих раундов:\n{history}\n\n"
                f"Новое уточнение пользователя:\n{followup_text}\n\n"
                "Продолжи задачу с текущего состояния экрана. Старые скриншоты не учитывай; "
                "ориентируйся на новый скриншот, который пришлет узел."
            )},
        ]
        followup_step_num = max((step.step_num for step in old_steps), default=0) + 1
        db.add(TaskStep(
            task_id=task.id,
            step_num=followup_step_num,
            model_commentary=f"Продолжение раунда {len(round_summaries)} от {username}",
            tool_name="user_followup",
            tool_result=followup_text,
            attachments=validate_attachments(payload.attachments),
        ))
        next_round = int(old_state.get("round_index", 0)) + 1
        metadata["round_summaries"] = round_summaries
        max_steps = payload.max_steps or int(os.getenv("MAX_STEPS", "200"))
        task.max_steps = max_steps
        metadata["max_steps"] = max_steps
        metadata["server_agent"] = {
            "messages": messages,
            "step_num": followup_step_num,
            "round_step_num": 0,
            "round_index": next_round,
            "round_start_step": followup_step_num + 1,
            "last_action_signature": None,
            "repeat_count": 0,
            "consecutive_click_count": 0,
        }
        task.task_metadata = metadata
        task.status = "queued"
        task.summary = None
        task.started_at = None
        task.finished_at = None
        task.duration_sec = None
        task.stop_requested_at = None
        task.lease_expires_at = None
        task.requested_by = username
        db.commit()
        db.refresh(task)
        return serialize_task(task)

    @app.post("/api/tasks/{task_id}/stop")
    def stop_task(task_id: uuid.UUID, _: str = Depends(require_admin), db: Session = Depends(get_db)) -> dict[str, str]:
        task = db.get(Task, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.status not in {"queued", "running"}:
            raise HTTPException(status_code=409, detail=f"Task is already {task.status}")
        task.stop_requested_at = utc_now()
        if task.status == "queued":
            task.status = "stopped"
            task.finished_at = utc_now()
            task.summary = "Stopped before execution"
        db.commit()
        return {"status": task.status, "message": "Stop requested"}

    @app.delete("/api/tasks/{task_id}", status_code=204)
    def delete_task(task_id: uuid.UUID, request: Request, _: str = Depends(require_admin), db: Session = Depends(get_db)):
        task = db.get(Task, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        root = request.app.state.artifact_root.resolve()
        for artifact in db.scalars(select(Artifact).where(Artifact.task_id == task.id)).all():
            path = (root / artifact.storage_key).resolve()
            if root in path.parents and path.is_file():
                path.unlink()
        db.delete(task)
        db.commit()
        return Response(status_code=204)

    @app.get("/api/tasks/{task_id}/steps/{step_num}/screenshot")
    def step_screenshot(task_id: uuid.UUID, step_num: int, request: Request,
                        _: str = Depends(require_admin), db: Session = Depends(get_db)):
        step = db.scalar(select(TaskStep).where(TaskStep.task_id == task_id, TaskStep.step_num == step_num))
        if step is None or step.screenshot_path is None:
            raise HTTPException(status_code=404, detail="Screenshot not found")
        root = request.app.state.artifact_root.resolve()
        path = (root / step.screenshot_path).resolve()
        if root not in path.parents or not path.is_file():
            raise HTTPException(status_code=404, detail="Screenshot file not found")
        return FileResponse(path, media_type="image/jpeg")

    @app.get("/api/nodes/{node_id}/screenshot")
    def latest_node_screenshot(node_id: uuid.UUID, request: Request,
                               _: str = Depends(require_admin), db: Session = Depends(get_db)):
        artifact = db.scalar(select(Artifact).where(Artifact.node_id == node_id).order_by(Artifact.created_at.desc()).limit(1))
        if artifact is None:
            raise HTTPException(status_code=404, detail="No screenshot available for this node")
        root = request.app.state.artifact_root.resolve()
        path = (root / artifact.storage_key).resolve()
        if root not in path.parents or not path.is_file():
            raise HTTPException(status_code=404, detail="Screenshot file not found")
        return FileResponse(path, media_type=artifact.media_type)

    @app.post("/api/nodes/{node_id}/screenshot", status_code=202)
    def request_node_screenshot(node_id: uuid.UUID, _: str = Depends(require_admin),
                                db: Session = Depends(get_db)) -> dict[str, Any]:
        node = db.get(AgentNode, node_id)
        if node is None or node.disabled_at is not None:
            raise HTTPException(status_code=404, detail="Node not found or disabled")
        if serialize_node(node)["status"] == "offline" and not _node_recently_active(node):
            raise HTTPException(status_code=409, detail="Node is offline")
        active_tasks = db.scalars(select(Task).where(
            Task.node_id == node.id, Task.status.in_(["queued", "running"])
        ).order_by(Task.created_at.desc())).all()
        for pending in active_tasks:
            if (pending.task_metadata or {}).get("operation") == "screenshot":
                return serialize_task(pending)
        task = Task(
            node_id=node.id, source="web", title=f"Live screenshot: {node.node_name}",
            requested_by="web-panel", task_metadata={"operation": "screenshot", "max_steps": 1},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return serialize_task(task)

    @app.post("/api/nodes/{node_id}/click", status_code=202)
    def queue_node_click(node_id: uuid.UUID, payload: NodeClick,
                         _: str = Depends(require_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
        node = db.get(AgentNode, node_id)
        if node is None or node.disabled_at is not None:
            raise HTTPException(status_code=404, detail="Node not found or disabled")
        if serialize_node(node)["status"] == "offline":
            raise HTTPException(status_code=409, detail="Node is offline")
        task = Task(
            node_id=node.id, source="web", title=f"Manual test click ({payload.x}, {payload.y})",
            requested_by="web-panel", task_metadata={"operation": "click", "x": payload.x, "y": payload.y},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return serialize_task(task)

    @app.get("/api/tasks/{task_id}/events")
    async def task_events(task_id: uuid.UUID, _: str = Depends(require_admin)) -> StreamingResponse:
        async def events():
            last_step = 0
            for _iteration in range(3600):
                with app.state.session_factory() as db:
                    task = db.get(Task, task_id)
                    if task is None:
                        yield "event: error\ndata: {\"message\":\"Task not found\"}\n\n"
                        return
                    steps = db.scalars(select(TaskStep).where(
                        TaskStep.task_id == task_id, TaskStep.step_num > last_step
                    ).order_by(TaskStep.step_num)).all()
                    for step in steps:
                        last_step = step.step_num
                        payload = json.dumps({"task": serialize_task(task), "step": {
                            "step_num": step.step_num, "model_commentary": step.model_commentary,
                            "tool_name": step.tool_name, "tool_args": step.tool_args,
                            "tool_result": step.tool_result,
                            "screenshot_url": f"/api/tasks/{task_id}/steps/{step.step_num}/screenshot" if step.screenshot_path else None,
                        }})
                        yield f"event: update\ndata: {payload}\n\n"
                    if task.status in {"completed", "stopped", "error"}:
                        yield f"event: finished\ndata: {json.dumps(serialize_task(task))}\n\n"
                        return
                yield ": keep-alive\n\n"
                await asyncio.sleep(1)
        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.get("/api/logs")
    def get_server_logs(_: str = Depends(require_admin), limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        log_path = PROJECT_ROOT / "web_panel.log"
        if not log_path.exists():
            return {"lines": []}
        with log_path.open("r", encoding="utf-8", errors="replace") as log_file:
            lines = log_file.readlines()[-limit:]
        return {"lines": [line.rstrip() for line in lines]}

    return app


app = create_app()
