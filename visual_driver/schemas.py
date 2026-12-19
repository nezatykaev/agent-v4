"""Строгие модели действий и их представление OpenAI Tools."""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

COORD_DESCRIPTION = "Нормализованная координата от 0 до 1000 по сетке на изображении, где (0, 0) — левый верхний угол, (1000, 1000) — правый нижний"
Coord = Annotated[float, Field(ge=0, le=1000, description=COORD_DESCRIPTION)]


class ActionModel(BaseModel):
    """Базовая модель действия с запретом неизвестных полей."""
    model_config = ConfigDict(extra="forbid")


class Click(ActionModel):
    """Клик мышью."""
    action: Literal["click"] = "click"
    x: Coord
    y: Coord
    button: Literal["left", "right", "middle"] = "left"
    clicks: int = Field(default=1, ge=1, le=3)
    coord_mode: Literal["norm_1000", "norm_1", "pixels"] = "norm_1000"


class DoubleClick(ActionModel):
    """Двойной клик мышью."""
    action: Literal["double_click"] = "double_click"
    x: Coord
    y: Coord
    coord_mode: Literal["norm_1000", "norm_1", "pixels"] = "norm_1000"


class RightClick(ActionModel):
    """Клик правой кнопкой."""
    action: Literal["right_click"] = "right_click"
    x: Coord
    y: Coord
    coord_mode: Literal["norm_1000", "norm_1", "pixels"] = "norm_1000"


class DragAndDrop(ActionModel):
    """Перетаскивание мышью между двумя точками."""
    action: Literal["drag_and_drop"] = "drag_and_drop"
    start_x: Coord
    start_y: Coord
    end_x: Coord
    end_y: Coord
    duration: float = Field(default=0.5, ge=0, le=30)
    coord_mode: Literal["norm_1000", "norm_1", "pixels"] = "norm_1000"


class TypeText(ActionModel):
    """Ввод текста."""
    action: Literal["type_text"] = "type_text"
    text: str
    interval: float = Field(default=0.03, ge=0, le=10)


class PressKey(ActionModel):
    """Нажатие клавиши."""
    action: Literal["press_key"] = "press_key"
    key: str = Field(min_length=1)


class Hotkey(ActionModel):
    """Комбинация клавиш."""
    action: Literal["hotkey"] = "hotkey"
    keys: list[str] = Field(min_length=1)


class Scroll(ActionModel):
    """Прокрутка колеса мыши."""
    action: Literal["scroll"] = "scroll"
    direction: Literal["down", "up"] = Field(description="Направление прокрутки: 'down' — вниз по странице, 'up' — вверх по странице")
    amount: int = Field(default=5, ge=1, le=20, description="Количество щелчков колеса мыши (всегда положительное число)")
    x: Coord | None = None
    y: Coord | None = None
    coord_mode: Literal["norm_1000", "norm_1", "pixels"] = "norm_1000"


class Wait(ActionModel):
    """Ожидание интерфейса."""
    action: Literal["wait"] = "wait"
    seconds: float = Field(ge=0, le=120)


class ListWindows(ActionModel):
    """Список окон рабочего стола X11."""
    action: Literal["list_windows"] = "list_windows"


class FocusWindow(ActionModel):
    """Находит и активирует окно по подстроке заголовка."""
    action: Literal["focus_window"] = "focus_window"
    title_substring: str = Field(min_length=1, description="Часть заголовка окна, например Chrome или Яндекс")


class OpenUrl(ActionModel):
    """Открывает HTTP(S) URL в браузере по умолчанию."""
    action: Literal["open_url"] = "open_url"
    url: str = Field(min_length=8, description="Полный URL с http:// или https://")


class RunShell(ActionModel):
    """Выполняет bash-команду на клиентском узле."""
    action: Literal["run_shell"] = "run_shell"
    command: str = Field(min_length=1, description="Bash-команда для выполнения в терминале Ubuntu на клиентском узле.")
    timeout_sec: int = Field(default=30, ge=1, le=300, description="Таймаут ожидания команды в секундах.")


class TaskCompleted(ActionModel):
    """Сигнал о завершении пользовательской задачи."""
    action: Literal["task_completed"] = "task_completed"
    summary: str


Action = Union[Click, DoubleClick, RightClick, DragAndDrop, TypeText, PressKey, Hotkey, Scroll, Wait, ListWindows, FocusWindow, OpenUrl, RunShell, TaskCompleted]
ACTION_MODELS: tuple[type[ActionModel], ...] = (Click, DoubleClick, RightClick, DragAndDrop, TypeText, PressKey, Hotkey, Scroll, Wait, ListWindows, FocusWindow, OpenUrl, RunShell, TaskCompleted)


def _clean_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """Удаляет неподдерживаемые Pydantic-метаданные из JSON Schema для Gemini."""
    cleaned: dict[str, Any] = {}
    for key, value in schema.items():
        if key in {"title", "default"}:
            continue
        if key == "anyOf" and isinstance(value, list):
            alternatives = [_clean_schema_for_gemini(item) for item in value if isinstance(item, dict)]
            non_null = [item for item in alternatives if item.get("type") != "null"]
            if len(non_null) == 1:
                cleaned.update(non_null[0])
                cleaned["nullable"] = True
            elif alternatives:
                cleaned[key] = alternatives
        elif key == "properties" and isinstance(value, dict):
            cleaned[key] = {name: _clean_schema_for_gemini(item) for name, item in value.items()}
        elif isinstance(value, dict):
            cleaned[key] = _clean_schema_for_gemini(value)
        elif isinstance(value, list):
            cleaned[key] = [
                _clean_schema_for_gemini(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            cleaned[key] = value
    return cleaned


def get_openai_tools(for_gemini: bool = False) -> list[dict[str, Any]]:
    """Возвращает OpenAI Tools; при необходимости очищает JSON Schema для Gemini."""
    tools: list[dict[str, Any]] = []
    for model in ACTION_MODELS:
        schema = model.model_json_schema()
        if for_gemini:
            schema = _clean_schema_for_gemini(schema)
        else:
            schema.pop("title", None)
        tools.append({"type": "function", "function": {
            "name": model.model_fields["action"].default,
            "description": model.__doc__ or "Выполнить действие GUI",
            "parameters": schema,
        }})
    return tools


def parse_action(name: str, arguments: str | dict[str, Any]) -> ActionModel:
    """Проверяет JSON аргументы и создает соответствующую модель действия."""
    import json

    payload = json.loads(arguments) if isinstance(arguments, str) else arguments
    for model in ACTION_MODELS:
        if model.model_fields["action"].default == name:
            return model.model_validate(payload)
    raise ValueError(f"Неизвестный инструмент: {name}")
