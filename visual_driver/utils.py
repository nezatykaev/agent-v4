"""Вспомогательные функции для изображений и координат."""

from __future__ import annotations

import base64
from io import BytesIO

from PIL import Image, ImageDraw


def normalize_to_pixels(
    x: float,
    y: float,
    mode: str,
    screen_width: int,
    screen_height: int,
    offset_x: int = 0,
    offset_y: int = 0,
) -> tuple[int, int]:
    """Преобразует координаты в глобальные пиксели выбранного монитора."""
    if screen_width <= 0 or screen_height <= 0:
        raise ValueError("Размер экрана должен быть положительным")
    if mode == "norm_1000":
        px = round(float(x) * (screen_width - 1) / 1000)
        py = round(float(y) * (screen_height - 1) / 1000)
    elif mode == "norm_1":
        px = round(float(x) * (screen_width - 1))
        py = round(float(y) * (screen_height - 1))
    elif mode == "pixels":
        px, py = round(float(x)), round(float(y))
    else:
        raise ValueError(f"Неизвестный режим координат: {mode}")
    local_x = min(max(px, 0), screen_width - 1)
    local_y = min(max(py, 0), screen_height - 1)
    return offset_x + local_x, offset_y + local_y


def draw_coordinate_grid(image: Image.Image, divisions: int = 20) -> Image.Image:
    """Рисует сетку 0..1000 с линиями через 50 и акцентами через 100."""
    result = image.convert("RGBA")
    overlay = Image.new("RGBA", result.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    width, height = result.size
    for index in range(divisions + 1):
        x = round(index * (width - 1) / divisions)
        y = round(index * (height - 1) / divisions)
        major = index % 2 == 0
        color = (30, 220, 255, 145 if major else 65)
        line_width = 2 if major else 1
        draw.line((x, 0, x, height - 1), fill=color, width=line_width)
        draw.line((0, y, width - 1, y), fill=color, width=line_width)
        if major:
            label = str(index * 50)
            draw.text((min(x + 3, max(0, width - 28)), min(y + 3, max(0, height - 16))), label,
                      fill=(255, 255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0, 230))
    return Image.alpha_composite(result, overlay).convert("RGB")


def draw_cursor_marker(
    image: Image.Image,
    cursor_x: int,
    cursor_y: int,
    offset_x: int,
    offset_y: int,
) -> Image.Image:
    """Отмечает красным прицелом курсор, если он находится на изображенном мониторе."""
    result = image.convert("RGB").copy()
    x = cursor_x - offset_x
    y = cursor_y - offset_y
    if not (0 <= x < result.width and 0 <= y < result.height):
        return result
    draw = ImageDraw.Draw(result)
    radius = 10
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=(255, 0, 0), width=4)
    draw.line((x - 15, y, x + 15, y), fill=(255, 0, 0), width=3)
    draw.line((x, y - 15, x, y + 15), fill=(255, 0, 0), width=3)
    draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(255, 255, 0))
    return result


def image_to_base64(image: Image.Image, quality: int = 85) -> str:
    """Кодирует изображение JPEG в base64 для OpenAI-compatible API."""
    buffer = BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=quality)
    return base64.b64encode(buffer.getvalue()).decode("ascii")
