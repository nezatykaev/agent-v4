"""Проверяет обмен данными с Gemini API."""

import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def main() -> None:
    key_path = Path(__file__).resolve().with_name("api.key")
    try:
        api_key = key_path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SystemExit(f"Не удалось прочитать {key_path}: {error}") from error
    if not api_key:
        raise SystemExit(f"Файл {key_path} пуст")

    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    payload = {
        "contents": [{"parts": [{"text": "Ответь одним словом: Gemini работает?"}]}]
    }
    request = Request(
        API_URL.format(model=model),
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Gemini API вернул HTTP {error.code}: {details}") from error
    except (URLError, TimeoutError) as error:
        raise SystemExit(f"Не удалось связаться с Gemini API: {error}") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SystemExit(f"Gemini API вернул некорректный JSON: {error}") from error

    text = "".join(
        part.get("text", "")
        for candidate in result.get("candidates", [])
        for part in candidate.get("content", {}).get("parts", [])
    ).strip()
    if not text:
        raise SystemExit(f"В ответе Gemini нет текста: {json.dumps(result, ensure_ascii=False)}")

    print(f"Gemini API: OK (модель {model})")
    print(f"Ответ: {text}")


if __name__ == "__main__":
    main()
