"""Быстрая проверка управления курсором через текущую X11-сессию."""

import os

import pyautogui
from dotenv import load_dotenv

from visual_driver.driver import VisualDriver


def main() -> None:
    """Перемещает курсор в центр настроенного монитора и печатает глобальные пиксели."""
    load_dotenv()
    print(f"DISPLAY={os.getenv('DISPLAY')} XAUTHORITY={os.getenv('XAUTHORITY')}", flush=True)
    driver = VisualDriver()
    print("Обнаруженные мониторы:", flush=True)
    for index, monitor in enumerate(driver.monitors):
        print(
            f"  index={index}: left={monitor['left']} top={monitor['top']} "
            f"size={monitor['width']}x{monitor['height']}" + (" (все мониторы)" if index == 0 else ""),
            flush=True,
        )
    target = driver._point(500, 500, "norm_1000")
    print(
        f"Монитор {driver.monitor_index}: left={driver.offset_x}, top={driver.offset_y}, "
        f"размер={driver.screen_width}x{driver.screen_height}; цель в пикселях={target}",
        flush=True,
    )
    print(f"Курсор до перемещения: {pyautogui.position()}", flush=True)
    pyautogui.moveTo(*target, duration=1)
    actual = tuple(pyautogui.position())
    if actual != target:
        print(f"Анимация остановилась в {actual}; выполняю точное позиционирование.", flush=True)
        pyautogui.moveTo(*target, duration=0)
        actual = tuple(pyautogui.position())
    print(f"Курсор после перемещения: {actual}", flush=True)
    if actual != target:
        raise RuntimeError(f"Курсор не достиг цели: target={target}, actual={actual}")


if __name__ == "__main__":
    main()
