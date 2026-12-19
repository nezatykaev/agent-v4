"""Захват экрана и безопасное управление мышью/клавиатурой."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from typing import Any
from urllib.parse import urlsplit

import mss
import pyautogui
import pyperclip
from PIL import Image

from .exceptions import ActionExecutionError, DisplayServerError
from .schemas import ActionModel, Click, DoubleClick, DragAndDrop, FocusWindow, Hotkey, ListWindows, OpenUrl, PressKey, RightClick, RunShell, Scroll, TaskCompleted, TypeText, Wait
from .utils import draw_coordinate_grid, draw_cursor_marker, image_to_base64, normalize_to_pixels

logger = logging.getLogger(__name__)


class VisualDriver:
    """Управляет X11 GUI и захватывает изображение основного монитора."""

    def __init__(self, pause: float = 0.2, monitor_index: int | None = None) -> None:
        """Проверяет графическое окружение и выбирает монитор для скриншотов и действий."""
        session_type = os.getenv("XDG_SESSION_TYPE", "").lower()
        display = os.getenv("DISPLAY")
        if session_type == "wayland" and not os.getenv("XVFB", ""):
            raise DisplayServerError("Обнаружен Wayland. Войдите в Ubuntu on Xorg (экран входа: шестеренка) либо запустите через Xvfb.")
        if not display:
            raise DisplayServerError("Переменная DISPLAY не задана. Запустите сессию X11/Xorg или используйте xvfb-run.")
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = pause
        try:
            cursor = pyautogui.position()
        except Exception as exc:
            cursor = f"unavailable ({exc})"
        logger.info("X11 diagnostics: DISPLAY=%s XDG_SESSION_TYPE=%s cursor=%s",
                    display, session_type or "unset", cursor)
        configured_index = os.getenv("MONITOR_INDEX", "1") if monitor_index is None else str(monitor_index)
        try:
            self.monitor_index = int(configured_index)
        except ValueError as exc:
            raise DisplayServerError(f"MONITOR_INDEX должен быть целым числом, получено: {configured_index!r}") from exc
        try:
            geometry = self._get_monitor_geometry()
        except Exception as exc:
            if isinstance(exc, DisplayServerError):
                raise
            raise DisplayServerError(f"Не удалось подключиться к X11 display {display}: {exc}") from exc
        logger.info("Выбран монитор MONITOR_INDEX=%d: left=%d top=%d size=%dx%d",
                    self.monitor_index, geometry["left"], geometry["top"], geometry["width"], geometry["height"])

    def _get_monitor_geometry(self) -> dict[str, int]:
        """Читает свежую конфигурацию X11 и выбирает доступный монитор."""
        with mss.mss() as capture:
            monitors = [dict(monitor) for monitor in capture.monitors]
        logger.info("Доступные мониторы: %s", [
            {key: monitor.get(key) for key in ("left", "top", "width", "height")}
            for monitor in monitors
        ])
        usable = [index for index, monitor in enumerate(monitors)
                  if int(monitor.get("width", 0)) > 0 and int(monitor.get("height", 0)) > 0]
        if not usable:
            raise DisplayServerError("X11 не вернул мониторов с корректными размерами")
        if self.monitor_index not in usable:
            self.monitor_index = 1 if 1 in usable else usable[0]
            logger.warning("Настроенный монитор недоступен; переключаюсь на MONITOR_INDEX=%d", self.monitor_index)
        self.monitors = monitors
        self.monitor = monitors[self.monitor_index]
        self.screen_width = int(self.monitor["width"])
        self.screen_height = int(self.monitor["height"])
        self.offset_x = int(self.monitor.get("left", 0))
        self.offset_y = int(self.monitor.get("top", 0))
        desktop = monitors[0]
        if (self.monitor_index != 0
                and self.screen_width == int(desktop.get("width", 0))
                and self.screen_height == int(desktop.get("height", 0))):
            self.offset_x = self.offset_y = 0
        return {"left": self.offset_x, "top": self.offset_y,
                "width": self.screen_width, "height": self.screen_height}

    def capture_screen(self, resize_factor: float = 1.0, draw_grid: bool = True, quality: int = 85, draw_cursor: bool = True) -> dict[str, Any]:
        """Захватывает выбранный монитор и возвращает JPEG в base64."""
        if resize_factor <= 0:
            raise ValueError("resize_factor должен быть больше нуля")
        try:
            self._get_monitor_geometry()
            with mss.mss() as capture:
                monitors = [dict(monitor) for monitor in capture.monitors]
                if self.monitor_index >= len(monitors) or int(monitors[self.monitor_index].get("width", 0)) <= 0 or int(monitors[self.monitor_index].get("height", 0)) <= 0:
                    self._get_monitor_geometry()
                    monitors = [dict(monitor) for monitor in capture.monitors]
                self.monitor = monitors[self.monitor_index]
                self.screen_width, self.screen_height = int(self.monitor["width"]), int(self.monitor["height"])
                self.offset_x, self.offset_y = int(self.monitor.get("left", 0)), int(self.monitor.get("top", 0))
                raw = capture.grab(self.monitor)
                image = Image.frombytes("RGB", raw.size, raw.rgb)
            original_size = image.size
            if draw_grid:
                image = draw_coordinate_grid(image)
            if draw_cursor:
                try:
                    cursor_x, cursor_y = pyautogui.position()
                    image = draw_cursor_marker(image, cursor_x, cursor_y, self.offset_x, self.offset_y)
                except Exception as exc:
                    logger.warning("Не удалось отметить положение курсора: %s", exc)
            if resize_factor != 1.0:
                size = (max(1, round(image.width * resize_factor)), max(1, round(image.height * resize_factor)))
                image = image.resize(size, Image.Resampling.LANCZOS)
            return {"base64_image": image_to_base64(image, quality), "original_size": original_size, "scaled_size": image.size}
        except Exception as exc:
            raise ActionExecutionError(f"Не удалось захватить экран: {exc}") from exc

    def _point(self, x: float, y: float, mode: str) -> tuple[int, int]:
        self._get_monitor_geometry()
        point = normalize_to_pixels(
            x, y, mode, self.screen_width, self.screen_height, self.offset_x, self.offset_y
        )
        margin = min(4, max(0, (min(self.screen_width, self.screen_height) - 1) // 2))
        point = (
            min(max(point[0], self.offset_x + margin), self.offset_x + self.screen_width - 1 - margin),
            min(max(point[1], self.offset_y + margin), self.offset_y + self.screen_height - 1 - margin),
        )
        logger.info("Координаты (%s,%s) [%s] -> пиксели %s", x, y, mode, point)
        return point

    def _move_cursor_to(self, x: int, y: int, duration: float = 0.25) -> None:
        """Move the pointer once using a smooth path for SDL/Wine games."""
        pyautogui.moveTo(x, y, duration=duration, tween=pyautogui.easeOutQuad)

    def click(self, x: float, y: float, button: str = "left", clicks: int = 1, coord_mode: str = "norm_1000") -> None:
        """Плавно перемещает курсор и нажимает указанную кнопку."""
        px, py = self._point(x, y, coord_mode)
        self._move_cursor_to(px, py)
        pyautogui.click(button=button, clicks=clicks)

    def double_click(self, x: float, y: float, coord_mode: str = "norm_1000") -> None:
        """Выполняет двойной клик."""
        self.click(x, y, clicks=2, coord_mode=coord_mode)

    def right_click(self, x: float, y: float, coord_mode: str = "norm_1000") -> None:
        """Открывает контекстное меню."""
        self.click(x, y, button="right", coord_mode=coord_mode)

    def drag_and_drop(self, start_x: float, start_y: float, end_x: float, end_y: float, duration: float = 0.5, coord_mode: str = "norm_1000") -> None:
        """Перетаскивает указатель между нормализованными точками."""
        sx, sy = self._point(start_x, start_y, coord_mode)
        ex, ey = self._point(end_x, end_y, coord_mode)
        self._move_cursor_to(sx, sy)
        pyautogui.dragTo(ex, ey, duration=duration, button="left")

    def type_text(self, text: str, interval: float = 0.03) -> None:
        """Вставляет любой текст из clipboard независимо от раскладки клавиатуры."""
        original = pyperclip.paste()
        try:
            pyperclip.copy(text)
            time.sleep(0.05)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.1)
        finally:
            pyperclip.copy(original)

    def press_key(self, key: str) -> None:
        """Нажимает одну клавишу."""
        pyautogui.press(key)

    def hotkey(self, *keys: str) -> None:
        """Нажимает комбинацию клавиш."""
        pyautogui.hotkey(*keys)

    def scroll(self, direction: str, amount: int = 5, x: float | None = None, y: float | None = None, coord_mode: str = "norm_1000") -> None:
        """Прокручивает колесо в указанном направлении у точки или курсора."""
        if direction not in {"down", "up"}:
            raise ValueError("direction должен быть 'down' или 'up'")
        if amount < 1:
            raise ValueError("amount должен быть положительным")
        if x is not None and y is not None:
            px, py = self._point(x, y, coord_mode)
            self._move_cursor_to(px, py, duration=0)
        pyautogui.scroll(-abs(amount) if direction == "down" else abs(amount))

    def wait(self, seconds: float) -> None:
        """Ожидает завершения анимации или загрузки интерфейса."""
        time.sleep(seconds)

    def list_windows(self) -> list[str]:
        """Возвращает заголовки окон X11 из вывода wmctrl -l."""
        if not shutil.which("wmctrl"):
            raise ActionExecutionError("Не найден wmctrl. Установите пакет: sudo apt install wmctrl xdotool")
        try:
            result = subprocess.run(["wmctrl", "-l"], capture_output=True, text=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ActionExecutionError(f"Не удалось получить список окон wmctrl: {exc}") from exc
        if result.returncode != 0:
            raise ActionExecutionError(f"wmctrl -l завершился с ошибкой: {result.stderr.strip()}")
        return [line for line in result.stdout.splitlines() if line.strip()]

    def focus_window(self, title_substring: str) -> dict[str, str]:
        """Активирует и разворачивает окно, найденное по части заголовка."""
        needle = title_substring.casefold()
        if not needle:
            raise ValueError("title_substring не должен быть пустым")
        wmctrl_path = shutil.which("wmctrl")
        if wmctrl_path:
            matching = next((line for line in self.list_windows() if needle in line.casefold()), None)
            if matching:
                window_id = matching.split(maxsplit=1)[0]
                commands = (
                    [wmctrl_path, "-ia", window_id],
                    [wmctrl_path, "-ir", window_id, "-b", "add,maximized_vert,maximized_horz"],
                )
                for command in commands:
                    result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
                    if result.returncode != 0:
                        raise ActionExecutionError(f"Команда {' '.join(command)} завершилась с ошибкой: {result.stderr.strip()}")
                logger.info("Активировано окно %s: %s", window_id, matching)
                return {"window_id": window_id, "title": matching, "backend": "wmctrl"}

        xdotool_path = shutil.which("xdotool")
        if xdotool_path:
            try:
                search = subprocess.run(
                    [xdotool_path, "search", "--name", re.escape(title_substring)],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                if search.returncode == 0 and search.stdout.strip():
                    window_id = search.stdout.splitlines()[0].strip()
                    activate = subprocess.run(
                        [xdotool_path, "windowactivate", "--sync", window_id],
                        capture_output=True, text=True, timeout=5, check=False,
                    )
                    if activate.returncode != 0:
                        raise ActionExecutionError(f"xdotool не смог активировать окно: {activate.stderr.strip()}")
                    subprocess.run([xdotool_path, "windowmaximize", window_id], capture_output=True,
                                   text=True, timeout=5, check=False)
                    return {"window_id": window_id, "title": title_substring, "backend": "xdotool"}
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ActionExecutionError(f"Ошибка поиска/активации окна через xdotool: {exc}") from exc
        raise ActionExecutionError(f"Окно с заголовком, содержащим {title_substring!r}, не найдено")

    def open_url(self, url: str) -> dict[str, str]:
        """Открывает HTTP(S) URL в браузере по умолчанию и ждет запуска."""
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Допустим только абсолютный URL с http:// или https://")
        if not shutil.which("xdg-open"):
            raise ActionExecutionError("Не найден xdg-open для открытия URL")
        try:
            process = subprocess.Popen(
                ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise ActionExecutionError(f"Не удалось запустить xdg-open: {exc}") from exc
        time.sleep(2)
        logger.info("Открыт URL через xdg-open (PID %s): %s", process.pid, url)
        return {"url": url, "pid": str(process.pid)}

    def run_shell(self, command: str, timeout_sec: int = 30) -> str:
        """Run a node-local bash command and bound captured output."""
        try:
            result = subprocess.run(
                command, shell=True, executable="/bin/bash", capture_output=True,
                text=True, timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode(errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            return (
                f"Command timed out after {timeout_sec} seconds. "
                "For long downloads, run it in the background, for example: "
                "nohup ... > ~/task.log 2>&1 &\n"
                f"stdout (last 2000 chars): {stdout[-2000:]}\n"
                f"stderr (last 2000 chars): {stderr[-2000:]}"
            )
        return (
            f"returncode: {result.returncode}\n"
            f"stdout (last 2000 chars): {result.stdout[-2000:]}\n"
            f"stderr (last 2000 chars): {result.stderr[-2000:]}"
        )

    def execute_action(self, action: ActionModel) -> dict[str, Any]:
        """Проверенно диспетчеризует модель действия и возвращает результат."""
        started = time.monotonic()
        try:
            if isinstance(action, Click): self.click(action.x, action.y, action.button, action.clicks, action.coord_mode)
            elif isinstance(action, DoubleClick): self.double_click(action.x, action.y, action.coord_mode)
            elif isinstance(action, RightClick): self.right_click(action.x, action.y, action.coord_mode)
            elif isinstance(action, DragAndDrop): self.drag_and_drop(action.start_x, action.start_y, action.end_x, action.end_y, action.duration, action.coord_mode)
            elif isinstance(action, TypeText): self.type_text(action.text, action.interval)
            elif isinstance(action, PressKey): self.press_key(action.key)
            elif isinstance(action, Hotkey): self.hotkey(*action.keys)
            elif isinstance(action, Scroll): self.scroll(action.direction, action.amount, action.x, action.y, action.coord_mode)
            elif isinstance(action, Wait): self.wait(action.seconds)
            elif isinstance(action, ListWindows): return {"windows": self.list_windows()}
            elif isinstance(action, FocusWindow): return self.focus_window(action.title_substring)
            elif isinstance(action, OpenUrl): return self.open_url(action.url)
            elif isinstance(action, RunShell): return {"output": self.run_shell(action.command, action.timeout_sec)}
            elif isinstance(action, TaskCompleted): return {"completed": True, "summary": action.summary}
            else: raise ValueError(f"Неподдерживаемое действие: {type(action).__name__}")
            return {"ok": True}
        except Exception as exc:
            raise ActionExecutionError(f"Действие {type(action).__name__} завершилось ошибкой: {exc}") from exc
        finally:
            logger.info("Действие %s выполнено за %.3f сек", type(action).__name__, time.monotonic() - started)
