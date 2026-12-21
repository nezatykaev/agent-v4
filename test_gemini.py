"""Проверяет обмен данными с Gemini API."""

import argparse
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def main() -> None:
    parser = argparse.ArgumentParser(description="Проверяет доступность Gemini API выбранным API-ключом")
    parser.add_argument(
        "--key-file",
        default=os.getenv("GEMINI_API_KEY_FILE", str(Path(__file__).resolve().with_name("api.key"))),
        help="Файл с API-ключом (по умолчанию ./api.key или GEMINI_API_KEY_FILE)",
    )
    parser.add_argument(
        "--model", default=os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
        help="Идентификатор модели (по умолчанию gemini-3.8-flash)",
    )
    parser.add_argument(
        "--key-index", type=int,
        help="Номер непустой строки-ключа (по умолчанию второй, если их несколько)",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="Таймаут запроса в секундах (по умолчанию 60)")
    args = parser.parse_args()
    key_path = Path(args.key_file).expanduser().resolve()
    try:
        keys = [line.strip() for line in key_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as error:
        raise SystemExit(f"Не удалось прочитать {key_path}: {error}") from error
    if not keys:
        raise SystemExit(f"Файл {key_path} пуст")
    key_index = args.key_index or (2 if len(keys) > 1 else 1)
    if key_index < 1 or key_index > len(keys):
        raise SystemExit(f"В файле {key_path} найдено ключей: {len(keys)}; индекс {key_index} недоступен")
    api_key = keys[key_index - 1]

    model = args.model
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
        with urlopen(request, timeout=args.timeout) as response:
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
