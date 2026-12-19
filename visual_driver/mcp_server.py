"""MCP stdio server exposing Ubuntu GUI controls to Kilo Code."""

from __future__ import annotations

import base64
import logging
import os
import sys
from pathlib import Path
from typing import Annotated, Literal

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Image
from pydantic import Field

from .agent_loop import run_agent
from .driver import VisualDriver

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
os.environ.setdefault("DISPLAY", ":1")
os.environ.setdefault("XAUTHORITY", os.path.expanduser("~/.Xauthority"))

mcp = FastMCP("ubuntu-visual-driver")
_driver: VisualDriver | None = None


def _get_driver() -> VisualDriver:
    """Lazily initialize the X11 driver on the first GUI tool call."""
    global _driver
    if _driver is None:
        _driver = VisualDriver()
    return _driver


@mcp.tool()
def run_gui_task(task: str, max_steps: Annotated[int, Field(ge=1, le=50)] = 15) -> str:
    """Run a multi-step GUI task. Выполнить многошаговую задачу в графическом интерфейсе Ubuntu."""
    return run_agent(task, driver=_get_driver(), max_steps=max_steps, configure_logs=False)


@mcp.tool()
def take_screenshot(draw_grid: bool = False) -> Image:
    """Capture the desktop. Сделать скриншот экрана для визуальной проверки."""
    screenshot = _get_driver().capture_screen(draw_grid=draw_grid, draw_cursor=False)
    return Image(data=base64.b64decode(screenshot["base64_image"]), format="jpeg")


@mcp.tool()
def list_open_windows() -> str:
    """List X11 windows. Показать список открытых окон рабочего стола."""
    windows = _get_driver().list_windows()
    return "\n".join(windows) if windows else "No windows found. Открытые окна не найдены."


@mcp.tool()
def focus_app(window_title: str) -> str:
    """Focus and maximize a window. Активировать и развернуть окно по части заголовка."""
    result = _get_driver().focus_window(window_title)
    return f"Focused window: {result['title']} (backend={result['backend']})"


@mcp.tool()
def gui_click(
    x: Annotated[float, Field(ge=0, le=1000, description="Normalized screen X coordinate from 0 to 1000")],
    y: Annotated[float, Field(ge=0, le=1000, description="Normalized screen Y coordinate from 0 to 1000")],
    clicks: Annotated[int, Field(ge=1, le=3)] = 1,
    button: Literal["left", "right", "middle"] = "left",
) -> str:
    """Click at normalized coordinates. Кликнуть по сетке координат 0..1000."""
    driver = _get_driver()
    px, py = driver._point(x, y, "norm_1000")
    driver.click(x, y, button=button, clicks=clicks, coord_mode="norm_1000")
    return f"Clicked ({x}, {y}) -> pixels ({px}, {py}), button={button}, clicks={clicks}"


@mcp.tool()
def gui_type_text(text: str, press_enter: bool = False) -> str:
    """Type text through the clipboard. Ввести текст через буфер обмена; опционально нажать Enter."""
    driver = _get_driver()
    driver.type_text(text)
    if press_enter:
        driver.press_key("enter")
    return f"Typed {len(text)} characters" + (" and pressed Enter" if press_enter else "")


def _configure_stdio_logging() -> None:
    """Route logs away from stdout, which is reserved for MCP JSON-RPC."""
    file_handler = logging.FileHandler(PROJECT_ROOT / "mcp_server.log", encoding="utf-8")
    stderr_handler = logging.StreamHandler(sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[file_handler, stderr_handler],
        force=True,
    )


def main() -> None:
    """Start the MCP server over stdio without writing logs to stdout."""
    _configure_stdio_logging()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
