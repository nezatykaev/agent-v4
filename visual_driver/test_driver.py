"""Тесты драйвера, схем и управления историей скриншотов."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from visual_driver.schemas import Click, Scroll, _clean_schema_for_gemini, get_openai_tools, parse_action
from visual_driver.utils import draw_coordinate_grid, draw_cursor_marker, normalize_to_pixels
from visual_driver.prompts import SYSTEM_PROMPT
from visual_driver.agent_loop import (
    _action_signature,
    _log_api_http_error,
    _update_repeat_counter,
    _unsupported_tool_option,
    load_api_key,
    run_agent,
    trim_old_images,
)


def test_telegram_resolves_normalized_default_and_auto_selects_live_node():
    from visual_driver.telegram_bot import _resolve_target_node

    nodes = [
        {"id": "a", "node_name": "home 1", "status": "online"},
        {"id": "b", "node_name": "office", "status": "busy"},
    ]
    assert _resolve_target_node(nodes, default_node_name=" HOME1 ")["id"] == "a"
    assert _resolve_target_node(nodes, default_node_name="missing")["id"] == "a"


def test_telegram_resolves_recently_seen_offline_node():
    from datetime import datetime, timedelta, timezone

    from visual_driver.telegram_bot import _resolve_target_node

    now = datetime.now(timezone.utc)
    nodes = [
        {"id": "old", "node_name": "old", "status": "offline",
         "last_seen_at": (now - timedelta(minutes=10)).isoformat()},
        {"id": "recent", "node_name": "home 1", "status": "offline",
         "last_seen_at": (now - timedelta(seconds=90)).isoformat()},
    ]
    assert _resolve_target_node(nodes, now=now)["id"] == "recent"
    assert _resolve_target_node(nodes + [{"id": "live", "node_name": "other", "status": "online"}],
                                default_node_name="old", now=now)["id"] == "live"
    assert _resolve_target_node(nodes + [{"id": "live", "node_name": "other", "status": "online"}],
                                selected_node_name="home 1", now=now)["id"] == "recent"


def test_recently_active_node_grace_window(monkeypatch):
    from datetime import timedelta

    from visual_driver.database import utc_now
    from visual_driver.web_panel import _node_recently_active

    node = SimpleNamespace(last_seen_at=utc_now() - timedelta(seconds=100))
    monkeypatch.setenv("NODE_RECENT_FALLBACK_SEC", "180")
    assert _node_recently_active(node)
    monkeypatch.setenv("NODE_RECENT_FALLBACK_SEC", "60")
    assert not _node_recently_active(node)


@pytest.mark.parametrize(("mode", "xy", "expected"), [
    ("norm_1000", (500, 500), (960, 540)),
    ("norm_1", (0.5, 0.5), (960, 540)),
    ("pixels", (9999, -1), (1919, 0)),
])
def test_normalize_to_pixels(mode, xy, expected):
    assert normalize_to_pixels(*xy, mode, 1920, 1080) == expected


def test_coordinate_clamping():
    assert normalize_to_pixels(-1, 1001, "norm_1000", 1920, 1080) == (0, 1079)


def test_normalize_to_pixels_accounts_for_monitor_offset_and_clamps_locally():
    assert normalize_to_pixels(500, 500, "norm_1000", 1920, 1080, 0, 1080) == (960, 1620)
    assert normalize_to_pixels(-50, 1100, "norm_1000", 1920, 1080, -1920, 1080) == (-1920, 2159)


def test_cursor_marker_is_drawn_only_when_cursor_is_inside_monitor():
    image = Image.new("RGB", (100, 80), "black")
    marked = draw_cursor_marker(image, 60, 50, 10, 10)
    assert marked.getpixel((50, 40)) == (255, 255, 0)
    unchanged = draw_cursor_marker(image, 5, 5, 10, 10)
    assert unchanged.getpixel((5, 5)) == (0, 0, 0)


def test_coordinate_grid_has_50_unit_minor_lines_and_100_unit_major_lines():
    image = Image.new("RGB", (1001, 1001), "black")
    grid = draw_coordinate_grid(image)
    assert grid.getpixel((550, 717)) != (0, 0, 0)
    assert grid.getpixel((525, 717)) == (0, 0, 0)
    assert "линиями через 50" in SYSTEM_PROMPT
    assert "Никогда не вызывай task_completed вслепую" in SYSTEM_PROMPT


@patch("visual_driver.driver.pyautogui")
def test_cursor_move_uses_one_smooth_pyautogui_path(mock_gui):
    from visual_driver.driver import VisualDriver

    driver = VisualDriver.__new__(VisualDriver)
    driver._move_cursor_to(50, 60)
    mock_gui.moveTo.assert_called_once_with(50, 60, duration=0.25, tween=mock_gui.easeOutQuad)


def test_monitor_geometry_refreshes_after_resolution_change(monkeypatch):
    from visual_driver.driver import VisualDriver

    geometries = [
        [{"left": 0, "top": 0, "width": 1920, "height": 2160},
         {"left": 0, "top": 1080, "width": 1920, "height": 1080}],
        [{"left": 0, "top": 0, "width": 800, "height": 600}],
    ]

    class FakeCapture:
        def __init__(self, monitors):
            self.monitors = monitors

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr("visual_driver.driver.mss.mss", lambda: FakeCapture(geometries.pop(0)))
    driver = VisualDriver.__new__(VisualDriver)
    driver.monitor_index = 1

    assert driver._point(500, 500, "norm_1000") == (960, 1620)
    assert driver._point(500, 500, "norm_1000") == (400, 300)
    assert driver.monitor_index == 0


def test_collapsed_virtual_screen_resets_stale_monitor_offset(monkeypatch):
    from visual_driver.driver import VisualDriver

    monitors = [
        {"left": 0, "top": 0, "width": 800, "height": 600},
        {"left": 0, "top": 1080, "width": 800, "height": 600},
    ]

    class FakeCapture:
        def __enter__(self):
            self.monitors = monitors
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr("visual_driver.driver.mss.mss", FakeCapture)
    driver = VisualDriver.__new__(VisualDriver)
    driver.monitor_index = 1
    assert driver._point(500, 500, "norm_1000") == (400, 300)
    assert (driver.offset_x, driver.offset_y) == (0, 0)


def test_click_coordinates_keep_four_pixel_edge_margin():
    from visual_driver.driver import VisualDriver

    driver = VisualDriver.__new__(VisualDriver)
    driver.screen_width, driver.screen_height = 800, 600
    driver.offset_x, driver.offset_y = 0, 0
    driver._get_monitor_geometry = lambda: None
    assert driver._point(0, 0, "norm_1000") == (4, 4)
    assert driver._point(1000, 1000, "norm_1000") == (795, 595)


@pytest.mark.parametrize(("direction", "expected_clicks"), [("down", -8), ("up", 8)])
@patch("visual_driver.driver.pyautogui")
def test_scroll_direction_maps_to_pyautogui_sign(mock_gui, direction, expected_clicks):
    from visual_driver.driver import VisualDriver

    driver = VisualDriver.__new__(VisualDriver)
    driver.screen_width, driver.screen_height = 1920, 1080
    driver.offset_x, driver.offset_y = 0, 0
    driver._get_monitor_geometry = lambda: None
    mock_gui.position.return_value = (576, 540)
    driver.scroll(direction, amount=8, x=300, y=500)
    mock_gui.scroll.assert_called_once_with(expected_clicks)
    mock_gui.moveTo.assert_called_once_with(576, 540, duration=0, tween=mock_gui.easeOutQuad)


@patch("visual_driver.driver.pyperclip")
@patch("visual_driver.driver.pyautogui")
@patch("visual_driver.driver.time.sleep")
@pytest.mark.parametrize("text", ["start", "Привет", "© !"])
def test_all_text_uses_and_restores_clipboard(mock_sleep, mock_gui, mock_clipboard, text):
    from visual_driver.driver import VisualDriver

    instance = VisualDriver.__new__(VisualDriver)
    mock_clipboard.paste.return_value = "old"
    instance.type_text(text)
    mock_clipboard.copy.assert_any_call(text)
    mock_clipboard.copy.assert_any_call("old")
    mock_gui.hotkey.assert_called_once_with("ctrl", "v")
    mock_gui.write.assert_not_called()
    assert [call.args[0] for call in mock_sleep.call_args_list] == [0.05, 0.1]


def test_schema_validation_and_tools():
    assert Click(x=0, y=1000).x == 0
    with pytest.raises(Exception):
        Click(x=1001, y=0)
    assert parse_action("click", '{"x": 3, "y": 4}').x == 3
    assert Scroll(direction="down").amount == 5
    with pytest.raises(Exception):
        Scroll(direction="down", amount=0)
    tools = get_openai_tools()
    assert any(tool["function"]["name"] == "task_completed" for tool in tools)
    assert all("0 до 1000" in field["description"]
               for field in Click.model_json_schema()["properties"].values() if field.get("type") == "number")
    assert {"list_windows", "focus_window", "open_url", "run_shell"}.issubset(
        {tool["function"]["name"] for tool in tools}
    )


def test_run_shell_success_and_nonzero_exit():
    from visual_driver.driver import VisualDriver
    driver = VisualDriver.__new__(VisualDriver)
    success = driver.run_shell("printf hello")
    assert "returncode: 0" in success and "hello" in success
    failure = driver.run_shell("printf problem >&2; exit 7")
    assert "returncode: 7" in failure and "problem" in failure


def test_run_shell_timeout_mentions_background_download():
    from visual_driver.driver import VisualDriver
    driver = VisualDriver.__new__(VisualDriver)
    with patch("visual_driver.driver.subprocess.run", side_effect=__import__("subprocess").TimeoutExpired("sleep 5", 1)):
        output = driver.run_shell("sleep 5", timeout_sec=1)
    assert "timed out" in output
    assert "nohup" in output and "~/task.log" in output


def test_trim_old_screenshots_keeps_two_images_and_text():
    messages = [{"role": "user", "content": [
        {"type": "text", "text": f"screen {i}"},
        {"type": "image_url", "image_url": {"url": str(i)}},
    ]} for i in range(4)]
    trim_old_images(messages)
    assert sum(any(part.get("type") == "image_url" for part in msg["content"] if isinstance(part, dict)) for msg in messages) == 2
    assert messages[0]["content"][0]["text"] == "screen 0"


def test_detects_unsupported_tool_api_options():
    assert _unsupported_tool_option(Exception("tool_choice required is unsupported")) == "tool_choice"
    assert _unsupported_tool_option(Exception("parallel_tool_calls is not supported")) == "parallel_tool_calls"
    assert _unsupported_tool_option(Exception("network timeout")) is None


def test_identical_consecutive_action_counter():
    signature = _action_signature("wait", {"seconds": 5.0})
    previous, count = _update_repeat_counter(signature, None, 0)
    previous, count = _update_repeat_counter(signature, previous, count)
    previous, count = _update_repeat_counter(signature, previous, count)
    assert count == 3
    _, count = _update_repeat_counter(_action_signature("wait", {"seconds": 2.0}), previous, count)
    assert count == 1


def test_task_history_visual_diff_and_repeated_click_guard(tmp_path):
    from io import BytesIO
    from types import SimpleNamespace

    from visual_driver.schemas import Click
    from visual_driver.web_panel import (
        _repeats_recent_click,
        _screenshot_diff_percent,
        _screenshot_diff_metrics,
        _task_step_history,
        _two_clicks_stagnant,
    )

    steps = [
        SimpleNamespace(step_num=1, tool_name="click", tool_args={"x": 500, "y": 500},
                        tool_result='{"ok": true}'),
        SimpleNamespace(step_num=2, tool_name="click", tool_args={"x": 505, "y": 503},
                        tool_result='{"ok": true}'),
    ]
    assert "Шаг 1: click" in _task_step_history(steps)
    assert '"ok": true' in _task_step_history(steps)
    long_history = _task_step_history([
        SimpleNamespace(step_num=index, tool_name="wait", tool_args={"seconds": 1}, tool_result="ok")
        for index in range(1, 21)
    ])
    assert "Пропущено более ранних шагов: 5" in long_history
    assert "Шаг 5:" not in long_history and "Шаг 6:" in long_history
    assert not _repeats_recent_click(Click(x=501, y=501), steps)
    assert _repeats_recent_click(Click(x=501, y=501), steps, static_click_streak=True)
    assert not _repeats_recent_click(Click(x=530, y=500), steps, static_click_streak=True)

    first = BytesIO()
    second = BytesIO()
    Image.new("RGB", (64, 64), "black").save(first, format="JPEG", quality=100)
    Image.new("RGB", (64, 64), "black").save(second, format="JPEG", quality=100)
    assert _screenshot_diff_percent(first.getvalue(), second.getvalue()) == 0
    second.seek(0)
    second.truncate(0)
    Image.new("RGB", (64, 64), "white").save(second, format="JPEG", quality=100)
    assert _screenshot_diff_percent(first.getvalue(), second.getvalue()) > 99

    from PIL import ImageDraw

    baseline = Image.new("RGB", (1920, 1080), "black")
    changed = baseline.copy()
    ImageDraw.Draw(changed).rectangle((944, 524, 976, 556), fill="white")
    baseline_path, changed_path = tmp_path / "baseline.jpg", tmp_path / "changed.jpg"
    baseline.save(baseline_path, format="JPEG", quality=98)
    changed.save(changed_path, format="JPEG", quality=98)
    baseline_bytes, changed_bytes = baseline_path.read_bytes(), changed_path.read_bytes()
    global_change, local_change = _screenshot_diff_metrics(
        baseline_bytes, changed_bytes, {"x": 500, "y": 500}
    )
    assert global_change < 0.5
    assert local_change >= 3.0

    click1 = SimpleNamespace(tool_name="click", tool_args={"x": 500, "y": 500},
                             screenshot_path="baseline.jpg")
    click2 = SimpleNamespace(tool_name="click", tool_args={"x": 505, "y": 502},
                             screenshot_path="baseline.jpg")
    assert not _two_clicks_stagnant([click1], baseline_bytes, tmp_path)[0]
    assert _two_clicks_stagnant([click1, click2], baseline_bytes, tmp_path)[0]
    click2_after_local_change = SimpleNamespace(
        tool_name="click", tool_args=click2.tool_args, screenshot_path="changed.jpg"
    )
    assert not _two_clicks_stagnant(
        [click1, click2_after_local_change], changed_bytes, tmp_path
    )[0]


def test_vlm_image_compression_and_rate_limit_retry_parsing():
    from io import BytesIO
    from types import SimpleNamespace

    from visual_driver.web_panel import (
        _compress_screenshot,
        _rate_limit_retry_seconds,
        _trim_previous_step_summaries,
    )

    source = BytesIO()
    Image.new("RGB", (1920, 1080), "#334455").save(source, format="PNG")
    with Image.open(BytesIO(_compress_screenshot(source.getvalue()))) as compressed:
        assert compressed.format == "JPEG"
        assert compressed.size == (1024, 576)
    portrait = BytesIO()
    Image.new("RGB", (600, 1600), "#334455").save(portrait, format="PNG")
    with Image.open(BytesIO(_compress_screenshot(portrait.getvalue()))) as compressed:
        assert compressed.size == (600, 1600)
        assert max(abs(a - b) for a, b in zip(compressed.getpixel((300, 800)), (51, 68, 85))) <= 2
    compact = BytesIO()
    Image.new("RGB", (800, 600), "#334455").save(compact, format="PNG")
    with Image.open(BytesIO(_compress_screenshot(compact.getvalue()))) as compressed:
        assert compressed.size == (800, 600)
        assert max(abs(a - b) for a, b in zip(compressed.getpixel((400, 300)), (51, 68, 85))) <= 2

    rate_limit = SimpleNamespace(
        response=SimpleNamespace(
            headers={}, text='{"error":{"message":"Please retry in 39.35553518s"}}',
        ),
    )
    assert _rate_limit_retry_seconds(rate_limit) == pytest.approx(39.35553518)
    retry_header = SimpleNamespace(response=SimpleNamespace(headers={"retry-after": "12"}, text=""))
    assert _rate_limit_retry_seconds(retry_header) == 12
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "История выполненных шагов в этой задаче: старая"}]},
        {"role": "user", "content": [{"type": "text", "text": "История выполненных шагов в этой задаче: актуальная"}]},
    ]
    _trim_previous_step_summaries(messages)
    assert messages[0]["content"] == []
    assert messages[1]["content"][0]["text"].endswith("актуальная")


def test_previous_click_annotation_leaves_target_center_visible():
    from io import BytesIO
    from types import SimpleNamespace

    from visual_driver.web_panel import _annotate_previous_click

    original = BytesIO()
    Image.new("RGB", (100, 100), (70, 90, 110)).save(original, format="PNG")
    annotated = _annotate_previous_click(original.getvalue(), SimpleNamespace(
        tool_name="click", tool_args={"x": 500, "y": 500, "coord_mode": "norm_1000"},
    ))
    with Image.open(BytesIO(annotated)) as image:
        center = image.getpixel((50, 50))
        ring = image.getpixel((36, 50))
        assert max(abs(a - b) for a, b in zip(center, (70, 90, 110))) <= 12
        assert ring[0] > ring[1]

def test_agent_sends_high_detail_and_requires_one_tool(monkeypatch):
    call = SimpleNamespace(
        id="tool-1",
        function=SimpleNamespace(name="task_completed", arguments='{"summary":"done"}'),
        model_dump=lambda exclude_none=True: {
            "id": "tool-1", "type": "function",
            "function": {"name": "task_completed", "arguments": '{"summary":"done"}'},
        },
    )
    message = SimpleNamespace(content=None, tool_calls=[call])
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    create = Mock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr("visual_driver.agent_loop.configure_logging", lambda: None)
    monkeypatch.setattr("visual_driver.agent_loop.OpenAI", lambda **kwargs: client)
    monkeypatch.setattr("visual_driver.agent_loop.load_api_key", lambda: "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")

    class FakeDriver:
        def capture_screen(self):
            return {"base64_image": "encoded"}

        def execute_action(self, action):
            return {"completed": True, "summary": action.summary}

    progress = []
    assert run_agent("test task", driver=FakeDriver(), max_steps=1,
                     on_step_callback=progress.append) == "done"
    assert [event["type"] for event in progress] == [
        "step_start", "action", "tool_result", "finished",
    ]
    request = create.call_args.kwargs
    assert request["tool_choice"] == "required"
    assert request["parallel_tool_calls"] is False
    screenshot_message = next(message for message in request["messages"]
                              if isinstance(message.get("content"), list))
    image_part = next(part for part in screenshot_message["content"] if part["type"] == "image_url")
    assert image_part["image_url"]["detail"] == "high"


def test_agent_honors_stop_event_before_starting_step(monkeypatch):
    import threading

    from visual_driver.agent_loop import run_agent

    monkeypatch.setattr("visual_driver.agent_loop.configure_logging", lambda: None)
    monkeypatch.setattr("visual_driver.agent_loop.load_api_key", lambda: "test-key")
    monkeypatch.setattr("visual_driver.agent_loop.OpenAI", lambda **kwargs: SimpleNamespace())
    stopped = threading.Event()
    stopped.set()

    class UnusedDriver:
        def capture_screen(self):
            raise AssertionError("screen should not be captured after stop")

    assert run_agent("test", driver=UnusedDriver(), stop_event=stopped) == "⏹ Выполнение прервано пользователем"


def test_api_key_file_has_priority_over_environment(tmp_path, monkeypatch):
    key_file = tmp_path / "api.key"
    monkeypatch.setenv("OPENAI_API_KEY", "environment-key")
    key_file.write_text("  file-key\n", encoding="utf-8")
    assert load_api_key(key_file) == "file-key"
    key_file.write_text("  \n", encoding="utf-8")
    assert load_api_key(key_file) == "environment-key"
    assert load_api_key(tmp_path / "missing.key") == "environment-key"


def test_http_400_404_error_logs_response_body(caplog):
    class ApiError(Exception):
        status_code = 404
        response = SimpleNamespace(text='{"error":{"message":"model not found"}}')

    _log_api_http_error(ApiError("Not Found"))
    assert "model not found" in caplog.text


def test_gemini_request_omits_detail_and_uses_compatible_tools(monkeypatch):
    call = SimpleNamespace(
        id="tool-1",
        function=SimpleNamespace(name="task_completed", arguments='{"summary":"done"}'),
        model_dump=lambda exclude_none=True: {
            "id": "tool-1", "type": "function",
            "function": {"name": "task_completed", "arguments": '{"summary":"done"}'},
        },
    )
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[call]))])
    create = Mock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr("visual_driver.agent_loop.configure_logging", lambda: None)
    monkeypatch.setattr("visual_driver.agent_loop.OpenAI", lambda **kwargs: client)
    monkeypatch.setattr("visual_driver.agent_loop.load_api_key", lambda: "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("MODEL_NAME", "gemini-3.5-flash-lite")

    class FakeDriver:
        def capture_screen(self):
            return {"base64_image": "encoded"}

        def execute_action(self, action):
            return {"completed": True, "summary": action.summary}

    assert run_agent("test task", driver=FakeDriver(), max_steps=1) == "done"
    request = create.call_args.kwargs
    assert request["model"] == "gemini-3.5-flash-lite"
    assert request["tool_choice"] == "auto"
    assert "parallel_tool_calls" not in request
    screenshot_message = next(message for message in request["messages"]
                              if isinstance(message.get("content"), list))
    image_part = next(part for part in screenshot_message["content"] if part["type"] == "image_url")
    assert "detail" not in image_part["image_url"]
    assert screenshot_message["content"] == [image_part]
    assert "только целевой текст" in SYSTEM_PROMPT.lower()
    for tool in request["tools"]:
        _assert_no_gemini_metadata(tool["function"]["parameters"])


def _assert_no_gemini_metadata(value):
    if isinstance(value, dict):
        assert "title" not in value
        assert "default" not in value
        assert "anyOf" not in value
        for child in value.values():
            _assert_no_gemini_metadata(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_gemini_metadata(child)


def test_clean_schema_for_gemini_removes_pydantic_fields_and_optional_anyof():
    cleaned = _clean_schema_for_gemini({
        "title": "Params",
        "properties": {
            "x": {
                "title": "X",
                "default": None,
                "description": "coordinate",
                "anyOf": [{"type": "number", "minimum": 0}, {"type": "null"}],
            },
        },
    })
    assert cleaned["properties"]["x"] == {
        "description": "coordinate", "type": "number", "minimum": 0, "nullable": True,
    }


def test_list_windows_uses_wmctrl(monkeypatch):
    from visual_driver.driver import VisualDriver

    monkeypatch.setattr("visual_driver.driver.shutil.which", lambda name: "/usr/bin/wmctrl")
    monkeypatch.setattr("visual_driver.driver.subprocess.run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="0x123 0 host Yandex Mail - Chrome\n", stderr=""
    ))
    assert VisualDriver.__new__(VisualDriver).list_windows() == ["0x123 0 host Yandex Mail - Chrome"]


def test_focus_window_activates_and_maximizes_matching_window(monkeypatch):
    from visual_driver.driver import VisualDriver

    monkeypatch.setattr("visual_driver.driver.shutil.which", lambda name: "/usr/bin/wmctrl")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        stdout = "0x123 0 host Yandex Mail - Chrome\n" if command == ["wmctrl", "-l"] else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr("visual_driver.driver.subprocess.run", fake_run)
    result = VisualDriver.__new__(VisualDriver).focus_window("yandex mail")
    assert result["window_id"] == "0x123"
    assert calls[1] == ["/usr/bin/wmctrl", "-ia", "0x123"]
    assert calls[2] == ["/usr/bin/wmctrl", "-ir", "0x123", "-b", "add,maximized_vert,maximized_horz"]


def test_open_url_uses_xdg_open_and_waits(monkeypatch):
    from visual_driver.driver import VisualDriver

    monkeypatch.setattr("visual_driver.driver.shutil.which", lambda name: "/usr/bin/xdg-open")
    popen = Mock(return_value=SimpleNamespace(pid=321))
    sleep = Mock()
    monkeypatch.setattr("visual_driver.driver.subprocess.Popen", popen)
    monkeypatch.setattr("visual_driver.driver.time.sleep", sleep)
    result = VisualDriver.__new__(VisualDriver).open_url("https://mail.example.test")
    assert result["pid"] == "321"
    assert popen.call_args.args[0] == ["xdg-open", "https://mail.example.test"]
    sleep.assert_called_once_with(2)
    with pytest.raises(ValueError):
        VisualDriver.__new__(VisualDriver).open_url("file:///etc/passwd")


def test_mcp_server_import_is_silent_and_registers_six_tools(capsys):
    import importlib
    import sys

    sys.modules.pop("visual_driver.mcp_server", None)
    server = importlib.import_module("visual_driver.mcp_server")
    assert capsys.readouterr().out == ""
    assert set(server.mcp._tool_manager._tools) == {
        "run_gui_task",
        "take_screenshot",
        "list_open_windows",
        "focus_app",
        "gui_click",
        "gui_type_text",
    }


def test_database_models_store_json_and_task_steps():
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.orm import Session

    from visual_driver.database import AgentNode, Artifact, Base, Task, TaskStep

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    assert {"agent_nodes", "tasks", "task_steps", "artifacts"}.issubset(set(inspect(engine).get_table_names()))
    with Session(engine) as db:
        node = AgentNode(node_name="test-node", token_hash="0" * 64)
        db.add(node)
        db.flush()
        task = Task(node_id=node.id, title="Test GUI task", source="web", task_metadata={"max_steps": 4})
        db.add(task)
        db.flush()
        db.add(TaskStep(task_id=task.id, step_num=1, tool_name="click", tool_args={"x": 500, "y": 500}))
        db.commit()
        stored = db.query(Task).filter_by(id=task.id).one()
        assert stored.task_metadata == {"max_steps": 4}
        assert stored.steps[0].tool_args == {"x": 500, "y": 500}


def test_control_plane_registers_node_claims_task_and_stores_screenshot(tmp_path, monkeypatch):
    from datetime import timedelta

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver.web_panel import create_app

    monkeypatch.setenv("ADMIN_USERNAME", "admin-test")
    monkeypatch.setenv("ADMIN_PASSWORD", "password-for-test-only")
    monkeypatch.setenv("AUTO_CREATE_TABLES", "true")
    monkeypatch.setenv("NODE_ONLINE_WINDOW_SEC", "60")
    monkeypatch.setenv("NODE_RECENT_FALLBACK_SEC", "180")
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    app = create_app(engine)
    admin = ("admin-test", "password-for-test-only")
    with TestClient(app) as client:
        created_node = client.post("/api/nodes", auth=admin, json={"node_name": "node-test"})
        assert created_node.status_code == 201
        token = created_node.json()["token"]
        node_headers = {"Authorization": f"Bearer {token}"}
        registration = client.post("/api/agents/register", headers=node_headers,
                                   json={"node_name": "node-test", "hostname": "host-test"})
        assert registration.status_code == 200
        from visual_driver.database import AgentNode, utc_now
        with app.state.session_factory() as db:
            node_record = db.query(AgentNode).filter_by(node_name="node-test").one()
            node_record.last_seen_at = utc_now() - timedelta(seconds=90)
            db.commit()
        created_task = client.post("/api/tasks", auth=admin,
                                   json={"node_name": "node-test", "title": "Open an app", "max_steps": 5})
        assert created_task.status_code == 201
        task_id = created_task.json()["id"]
        claimed = client.get("/api/agent/jobs/next", headers=node_headers)
        assert claimed.status_code == 200
        assert claimed.json()["id"] == task_id
        image = base64.b64encode(b"\xff\xd8\xfftest-jpeg").decode("ascii")
        event = client.post(f"/api/agent/jobs/{task_id}/events", headers=node_headers, json={
            "step_num": 1, "event_type": "step_start", "screenshot_base64": image,
        })
        assert event.status_code == 202
        details = client.get(f"/api/tasks/{task_id}", auth=admin)
        assert details.status_code == 200
        screenshot_url = details.json()["steps"][0]["screenshot_url"]
        screenshot = client.get(screenshot_url, auth=admin)
        assert screenshot.status_code == 200
        assert screenshot.content == b"\xff\xd8\xfftest-jpeg"
        stop = client.post(f"/api/tasks/{task_id}/stop", auth=admin)
        assert stop.status_code == 200
        stop_status = client.get(f"/api/agent/jobs/{task_id}/stop", headers=node_headers)
        assert stop_status.json()["stop_requested"] is True
        client.post(f"/api/agent/jobs/{task_id}/finish", headers=node_headers,
                    json={"status": "stopped", "summary": "Stopped by test"})
        node_id = created_node.json().get("id")
        if node_id is None:
            node_id = client.get("/api/nodes", auth=admin).json()[0]["id"]
        queued_click = client.post(f"/api/nodes/{node_id}/click", auth=admin,
                                   json={"x": 500, "y": 500})
        assert queued_click.status_code == 202
        click_job = client.get("/api/agent/jobs/next", headers=node_headers).json()
        assert click_job["operation"] == "click"
        assert (click_job["x"], click_job["y"]) == (500, 500)
        client.post(f"/api/agent/jobs/{click_job['id']}/finish", headers=node_headers,
                    json={"status": "completed", "summary": "test click done"})
        live_request = client.post(f"/api/nodes/{node_id}/screenshot", auth=admin)
        assert live_request.status_code == 202
        screenshot_job = client.get("/api/agent/jobs/next", headers=node_headers).json()
        assert screenshot_job["operation"] == "screenshot"


def test_node_worker_buffers_and_flushes_events(tmp_path):
    from visual_driver.agent_worker import ControlPlaneClient

    client = ControlPlaneClient("http://control.invalid", "token", "node-test", tmp_path)
    try:
        def unavailable(*args, **kwargs):
            raise OSError("offline")

        client.request = unavailable
        event = {"step_num": 1, "event_type": "commentary", "model_commentary": "queued"}
        client.post_event("task-123", event)
        outbox = tmp_path / "task-123.jsonl"
        assert outbox.exists()
        assert json.loads(outbox.read_text(encoding="utf-8")) == event
        sent = []
        client.request = lambda method, path, **kwargs: sent.append((method, path, kwargs["json"]))
        client.flush_outbox()
        assert sent == [("POST", "/api/agent/jobs/task-123/events", event)]
        assert not outbox.exists()
    finally:
        client.close()


def test_cyrillic_node_installer_bundle_and_token_rotation(tmp_path, monkeypatch):
    import tarfile
    from io import BytesIO
    from pathlib import Path
    from shutil import copyfile

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver.web_panel import create_app

    monkeypatch.setenv("ADMIN_USERNAME", "installer-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "installer-test-password")
    monkeypatch.setenv("AUTO_CREATE_TABLES", "true")
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("PUBLIC_LOCAL_URL", "http://192.168.1.47:8080")
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(create_app(engine)) as client:
        auth = ("installer-admin", "installer-test-password")
        created = client.post("/api/nodes", auth=auth, json={"node_name": "дом1"})
        assert created.status_code == 201
        node = created.json()
        assert node["public_local_url"] == "http://192.168.1.47:8080"
        bundle = client.get("/api/bundle/node.tar.gz", params={"token": node["token"]})
        assert bundle.status_code == 200
        with tarfile.open(fileobj=BytesIO(bundle.content), mode="r:gz") as archive:
            members = set(archive.getnames())
        assert "requirements.node.txt" in members
        assert "start.sh" in members
        assert "visual_driver/agent_worker.py" in members
        assert "visual_driver/agent_loop.py" not in members

        from visual_driver import web_panel
        source_root = web_panel.PROJECT_ROOT
        partial_root = tmp_path / "partial-bundle-root"
        required_files = [
            "visual_driver/__init__.py", "visual_driver/driver.py", "visual_driver/agent_worker.py",
            "visual_driver/schemas.py", "visual_driver/utils.py", "visual_driver/exceptions.py",
            "requirements.node.txt",
        ]
        for name in required_files:
            destination = partial_root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source_root / name, destination)
        monkeypatch.setattr(web_panel, "PROJECT_ROOT", partial_root)
        partial_bundle = client.get("/api/bundle/node.tar.gz", params={"token": node["token"]})
        assert partial_bundle.status_code == 200
        with tarfile.open(fileobj=BytesIO(partial_bundle.content), mode="r:gz") as archive:
            assert "start.sh" not in archive.getnames()
            assert "requirements.node.txt" in archive.getnames()
        monkeypatch.setattr(web_panel, "PROJECT_ROOT", source_root)

        installer = client.get(f"/install/{node['node_name']}", params={"token": node["token"]})
        assert installer.status_code == 200
        assert "systemctl --user enable --now visual-driver-node.service" in installer.text
        assert "дом1" in installer.text
        import subprocess
        checked = subprocess.run(["bash", "-n"], input=installer.text, text=True, capture_output=True)
        assert checked.returncode == 0, checked.stderr
        rotated = client.post(f"/api/nodes/{node['id']}/token", auth=auth)
        assert rotated.status_code == 200
        assert rotated.json()["public_local_url"] == "http://192.168.1.47:8080"
        assert client.get("/api/bundle/node.tar.gz", params={"token": node["token"]}).status_code == 403
        assert client.get("/api/bundle/node.tar.gz", params={"token": rotated.json()["token"]}).status_code == 200


def test_server_decides_and_persists_node_actions(tmp_path, monkeypatch):
    import base64
    from io import BytesIO

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver.web_panel import create_app

    monkeypatch.setenv("ADMIN_USERNAME", "decision-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "decision-test-password")
    monkeypatch.setenv("AUTO_CREATE_TABLES", "true")
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("ATTACHMENTS_DIR", str(tmp_path / "attachments"))
    monkeypatch.setenv("OPENAI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    monkeypatch.setattr("visual_driver.web_panel.load_api_key", lambda: "server-only-test-key")

    def completion(name, arguments, call_id):
        call = SimpleNamespace(
            id=call_id,
            function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
            model_dump=lambda exclude_none=True: {
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            },
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Действие", tool_calls=[call]))])

    responses = [completion("click", {"x": 200, "y": 300}, "call-1"),
                 completion("click", {"x": 205, "y": 303}, "call-2"),
                 completion("click", {"x": 204, "y": 302}, "call-3"),
                 completion("task_completed", {"summary": "Готово"}, "call-4"),
                 completion("task_completed", {"summary": "Уточнение выполнено"}, "call-5")]
    model_requests = []
    sleep_calls = []
    monkeypatch.setattr("visual_driver.web_panel.time.sleep", sleep_calls.append)
    monkeypatch.setattr("visual_driver.web_panel.OpenAI", lambda **kwargs: SimpleNamespace())
    def fake_completion(_client, request):
        model_requests.append(request)
        if len(model_requests) == 1:
            error = RuntimeError("HTTP 429 RESOURCE_EXHAUSTED")
            error.status_code = 429
            error.response = SimpleNamespace(
                status_code=429, headers={},
                text='{"error":{"message":"Please retry in 39s"}}',
            )
            raise error
        return responses.pop(0)
    monkeypatch.setattr("visual_driver.web_panel._create_completion", fake_completion)
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(create_app(engine)) as client:
        admin = ("decision-admin", "decision-test-password")
        node_result = client.post("/api/nodes", auth=admin, json={"node_name": "дом1"}).json()
        node_headers = {"Authorization": f"Bearer {node_result['token']}"}
        client.post("/api/agents/register", headers=node_headers,
                    json={"node_name": "дом1", "hostname": "desktop"})
        ref = BytesIO()
        Image.new("RGB", (1400, 700), "#d04050").save(ref, format="PNG")
        uploaded = client.post("/api/attachments/upload", auth=admin,
                               files=[("files", ("reference.png", ref.getvalue(), "image/png")),
                                      ("files", ("reference-copy.png", ref.getvalue(), "image/png"))])
        assert uploaded.status_code == 200
        refs = uploaded.json()["files"]
        assert len(refs) == 2
        served = client.get(refs[0]["url"], auth=admin)
        assert served.status_code == 200
        with Image.open(BytesIO(served.content)) as optimized:
            assert optimized.size == (1280, 640)
        created = client.post("/api/tasks", auth=admin,
                              json={"node_name": "дом1", "title": "Открой окно", "max_steps": 3,
                                    "attachments": refs}).json()
        polled = client.get("/api/node/poll", headers=node_headers).json()
        assert polled["id"] == created["id"]
        screenshot = BytesIO()
        Image.new("RGB", (320, 200), "#202020").save(screenshot, format="JPEG")
        image = base64.b64encode(screenshot.getvalue()).decode("ascii")
        first = client.post(f"/api/node/tasks/{created['id']}/decide", headers=node_headers, json={
            "request_id": "decision-1", "base64_image": image,
            "resolution": {"width": 1920, "height": 1080},
        })
        assert first.status_code == 200
        assert first.json()["action_type"] == "click"
        assert first.json()["arguments"]["x"] == 200
        result = client.post(f"/api/node/tasks/{created['id']}/result", headers=node_headers, json={
            "step_num": first.json()["step_num"], "action_type": "click", "arguments": {"x": 200, "y": 300},
            "result": {"ok": True},
        })
        assert result.status_code == 200
        second = client.post(f"/api/node/tasks/{created['id']}/decide", headers=node_headers, json={
            "request_id": "decision-2", "base64_image": image,
            "resolution": {"width": 1920, "height": 1080}, "last_tool_result": {"ok": True},
        })
        assert second.status_code == 200
        assert second.json()["action_type"] == "click"
        second_result = client.post(f"/api/node/tasks/{created['id']}/result", headers=node_headers, json={
            "step_num": second.json()["step_num"], "action_type": "click", "arguments": {"x": 205, "y": 303},
            "result": {"ok": True},
        })
        assert second_result.status_code == 200
        third = client.post(f"/api/node/tasks/{created['id']}/decide", headers=node_headers, json={
            "request_id": "decision-3", "base64_image": image,
            "resolution": {"width": 1920, "height": 1080}, "last_tool_result": {"ok": True},
        })
        assert third.status_code == 200
        assert third.json()["action_type"] == "task_completed"
        assert sleep_calls == [39.0]
        history_request = model_requests[3]
        history_text = "\n".join(
            part["text"] for message in history_request["messages"]
            if isinstance(message.get("content"), list) for part in message["content"]
            if part.get("type") == "text"
        )
        assert "История выполненных шагов в этой задаче" in history_text
        assert "Шаг 2: click" in history_text
        assert 'Результат: {"ok": true}' in history_text
        assert "Два клика подряд" in history_text
        current_images = [
            part["image_url"]["url"] for message in history_request["messages"]
            if isinstance(message.get("content"), list) for part in message["content"]
            if part.get("type") == "image_url"
        ]
        current_image = current_images[-1]
        marked = Image.open(BytesIO(base64.b64decode(current_image.split(",", 1)[1])))
        assert marked.getpixel((64, 60))[0] <= marked.getpixel((64, 60))[1] * 1.5
        assert marked.getpixel((50, 60))[0] > marked.getpixel((50, 60))[1] * 1.2
        assert sum(
            1 for message in history_request["messages"] if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "image_url"
        ) == 3
        request_text = json.dumps(history_request["messages"], ensure_ascii=False)
        assert request_text.count("Референсное изображение от пользователя") == 2
        assert "Текущий скриншот экрана узла" in request_text
        validation_messages = json.dumps(model_requests[4]["messages"], ensure_ascii=False)
        assert "клик почти совпадает с двумя предыдущими" in validation_messages
        assert "call-3" in validation_messages
        gemini_request = model_requests[1]
        assert gemini_request["tool_choice"] == "auto"
        assert "parallel_tool_calls" not in gemini_request
        image_parts = [part for message in gemini_request["messages"]
                       if isinstance(message.get("content"), list) for part in message["content"]
                       if part.get("type") == "image_url"]
        assert len(image_parts) == 3
        assert "detail" not in image_parts[0]["image_url"]

        def assert_clean_gemini_schema(value):
            if isinstance(value, dict):
                assert "title" not in value
                assert "default" not in value
                for child in value.values():
                    assert_clean_gemini_schema(child)
            elif isinstance(value, list):
                for child in value:
                    assert_clean_gemini_schema(child)

        assert_clean_gemini_schema(gemini_request["tools"])

        details = client.get(f"/api/tasks/{created['id']}", auth=admin).json()
        assert len(details["attachments"]) == 2
        assert details["status"] == "completed"
        assert details["summary"] == "Готово"
        assert [step["tool_name"] for step in details["steps"]] == [
            "rate_limit_wait", "click", "click", "task_completed",
        ]
        assert "Ожидание сброса лимита: 39 сек." in details["steps"][0]["model_commentary"]

        followup = client.post(f"/api/tasks/{created['id']}/followup", auth=admin, json={
            "message": "Теперь проверь результат", "max_steps": 4,
        })
        assert followup.status_code == 202
        assert followup.json()["id"] == created["id"]
        assert followup.json()["status"] == "queued"
        poll_followup = client.get("/api/node/poll", headers=node_headers).json()
        assert poll_followup["id"] == created["id"]
        assert poll_followup["max_steps"] == 4
        fourth = client.post(f"/api/node/tasks/{created['id']}/decide", headers=node_headers, json={
            "request_id": "decision-4", "base64_image": image,
            "resolution": {"width": 1920, "height": 1080},
        })
        assert fourth.status_code == 200
        assert fourth.json()["action_type"] == "task_completed"
        followup_request = model_requests[5]
        assert followup_request["tool_choice"] == "auto"
        followup_messages = followup_request["messages"]
        assert "Открой окно" in json.dumps(followup_messages, ensure_ascii=False)
        assert "Теперь проверь результат" in json.dumps(followup_messages, ensure_ascii=False)
        assert sum(
            1 for message in followup_messages if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "image_url"
        ) == 3
        details = client.get(f"/api/tasks/{created['id']}", auth=admin).json()
        assert [step["tool_name"] for step in details["steps"]] == [
            "rate_limit_wait", "click", "click", "task_completed", "user_followup", "task_completed",
        ]
        custom_limit = client.post("/api/tasks", auth=admin, json={
            "node_name": "дом1", "title": "Долгая задача", "max_steps": 3000,
        })
        assert custom_limit.status_code == 201
        assert custom_limit.json()["max_steps"] == 3000


def test_server_retries_transient_503_and_persists_wait_step(tmp_path, monkeypatch):
    from io import BytesIO

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver.web_panel import create_app

    monkeypatch.setenv("ADMIN_USERNAME", "retry-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "retry-test-password")
    monkeypatch.setenv("AUTO_CREATE_TABLES", "true")
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.example/v1")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    monkeypatch.setattr("visual_driver.web_panel.load_api_key", lambda: "test-key")
    monkeypatch.setattr("visual_driver.web_panel.time.sleep", lambda seconds: pauses.append(seconds))

    call = SimpleNamespace(
        id="retry-call", function=SimpleNamespace(name="task_completed", arguments='{"summary":"Готово"}'),
        model_dump=lambda exclude_none=True: {
            "id": "retry-call", "type": "function",
            "function": {"name": "task_completed", "arguments": '{"summary":"Готово"}'},
        },
    )
    completion = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=None, tool_calls=[call])
    )])
    transient_error = RuntimeError("HTTP 503 UNAVAILABLE: high demand")
    transient_error.status_code = 503
    transient_error.response = SimpleNamespace(status_code=503, headers={}, text="UNAVAILABLE: high demand")
    calls, pauses = [], []

    def complete(_client, _request):
        calls.append(True)
        if len(calls) == 1:
            raise transient_error
        return completion

    monkeypatch.setattr("visual_driver.web_panel._create_completion", complete)
    monkeypatch.setattr("visual_driver.web_panel.OpenAI", lambda **_kwargs: object())
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(create_app(engine)) as client:
        auth = ("retry-admin", "retry-test-password")
        node = client.post("/api/nodes", auth=auth, json={"node_name": "retry-node"}).json()
        headers = {"Authorization": f"Bearer {node['token']}"}
        client.post("/api/agents/register", headers=headers,
                    json={"node_name": "retry-node", "hostname": "test"})
        task = client.post("/api/tasks", auth=auth,
                           json={"node_name": "retry-node", "title": "Выполни тест"}).json()
        client.get("/api/node/poll", headers=headers)
        screenshot = BytesIO()
        Image.new("RGB", (100, 80), "#334455").save(screenshot, format="JPEG")
        result = client.post(f"/api/node/tasks/{task['id']}/decide", headers=headers, json={
            "request_id": "retry-request",
            "base64_image": base64.b64encode(screenshot.getvalue()).decode("ascii"),
            "resolution": {"width": 100, "height": 80},
        })
        assert result.status_code == 200
        assert result.json()["action_type"] == "task_completed"
        details = client.get(f"/api/tasks/{task['id']}", auth=auth).json()

    assert len(calls) == 2
    assert pauses == [3]
    retry_step = next(step for step in details["steps"] if step["tool_name"] == "api_retry_wait")
    assert retry_step["model_commentary"] == (
        "Попытка 1/10: сервер модели занят (HTTP 503), повтор через 3 сек..."
    )
    assert details["status"] == "completed"


def test_server_retries_ten_times_then_uses_fallback_model(tmp_path, monkeypatch):
    from io import BytesIO

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver.web_panel import create_app

    monkeypatch.setenv("ADMIN_USERNAME", "fallback-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "fallback-test-password")
    monkeypatch.setenv("AUTO_CREATE_TABLES", "true")
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.example/v1")
    monkeypatch.setenv("MODEL_NAME", "gemini-3.8-flash")
    monkeypatch.setenv("FALLBACK_MODEL_NAME", "gemini-3.5-flash-lite")
    monkeypatch.setattr("visual_driver.web_panel.load_api_key", lambda: "test-key")

    delays = (3, 5, 8, 12, 15, 20, 25, 30, 40, 50)
    pauses, requested_models = [], []
    monkeypatch.setattr("visual_driver.web_panel.time.sleep", lambda seconds: pauses.append(seconds))
    call = SimpleNamespace(
        id="fallback-call", function=SimpleNamespace(name="task_completed", arguments='{"summary":"Готово"}'),
        model_dump=lambda exclude_none=True: {
            "id": "fallback-call", "type": "function",
            "function": {"name": "task_completed", "arguments": '{"summary":"Готово"}'},
        },
    )
    completion = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=None, tool_calls=[call])
    )])
    overloaded = RuntimeError("HTTP 503 UNAVAILABLE: high demand")
    overloaded.status_code = 503
    overloaded.response = SimpleNamespace(status_code=503, headers={}, text="UNAVAILABLE: high demand")

    def complete(_client, request):
        requested_models.append(request["model"])
        if request["model"] == "gemini-3.8-flash":
            raise overloaded
        return completion

    monkeypatch.setattr("visual_driver.web_panel._create_completion", complete)
    monkeypatch.setattr("visual_driver.web_panel.OpenAI", lambda **_kwargs: object())
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(create_app(engine)) as client:
        auth = ("fallback-admin", "fallback-test-password")
        node = client.post("/api/nodes", auth=auth, json={"node_name": "fallback-node"}).json()
        headers = {"Authorization": f"Bearer {node['token']}"}
        client.post("/api/agents/register", headers=headers,
                    json={"node_name": "fallback-node", "hostname": "test"})
        task = client.post("/api/tasks", auth=auth,
                           json={"node_name": "fallback-node", "title": "Выполни тест"}).json()
        client.get("/api/node/poll", headers=headers)
        screenshot = BytesIO()
        Image.new("RGB", (100, 80), "#334455").save(screenshot, format="JPEG")
        result = client.post(f"/api/node/tasks/{task['id']}/decide", headers=headers, json={
            "request_id": "fallback-request",
            "base64_image": base64.b64encode(screenshot.getvalue()).decode("ascii"),
            "resolution": {"width": 100, "height": 80},
        })
        assert result.status_code == 200
        assert result.json()["action_type"] == "task_completed"
        details = client.get(f"/api/tasks/{task['id']}", auth=auth).json()

    assert requested_models == ["gemini-3.8-flash"] * 11 + ["gemini-3.5-flash-lite"]
    assert pauses == list(delays)
    retry_steps = [step for step in details["steps"] if step["tool_name"] == "api_retry_wait"]
    assert len(retry_steps) == 10
    assert "Попытка 3/10" in retry_steps[2]["model_commentary"]
    assert "8 сек" in retry_steps[2]["model_commentary"]
    assert any(step["tool_name"] == "api_fallback" for step in details["steps"])
    assert details["status"] == "completed"


def test_ollama_local_vision_request_uses_clean_tools_and_long_timeout(tmp_path, monkeypatch):
    from io import BytesIO

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver.web_panel import create_app

    monkeypatch.setenv("ADMIN_USERNAME", "ollama-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "ollama-test-password")
    monkeypatch.setenv("AUTO_CREATE_TABLES", "true")
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("MODEL_NAME", "qwen2.5vl:32b")
    monkeypatch.setattr("visual_driver.web_panel.load_api_key", lambda: "ollama-test-key")

    call = SimpleNamespace(
        id="ollama-call", function=SimpleNamespace(name="task_completed", arguments='{"summary":"Готово"}'),
        model_dump=lambda exclude_none=True: {
            "id": "ollama-call", "type": "function",
            "function": {"name": "task_completed", "arguments": '{"summary":"Готово"}'},
        },
    )
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[call]))])
    completion_requests, client_options, http_options = [], {}, {}
    monkeypatch.setattr("visual_driver.web_panel._create_completion",
                        lambda _client, request: completion_requests.append(request) or response)

    class FakeHttpClient:
        def __init__(self, **kwargs):
            http_options.update(kwargs)

        def close(self):
            pass

    monkeypatch.setattr("visual_driver.web_panel.httpx.Client", FakeHttpClient)
    monkeypatch.setattr("visual_driver.web_panel.OpenAI", lambda **kwargs: client_options.update(kwargs) or object())
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(create_app(engine)) as client:
        auth = ("ollama-admin", "ollama-test-password")
        node = client.post("/api/nodes", auth=auth, json={"node_name": "ollama-node"}).json()
        headers = {"Authorization": f"Bearer {node['token']}"}
        client.post("/api/agents/register", headers=headers,
                    json={"node_name": "ollama-node", "hostname": "test"})
        task = client.post("/api/tasks", auth=auth,
                           json={"node_name": "ollama-node", "title": "Проверь интерфейс"}).json()
        client.get("/api/node/poll", headers=headers)
        image = BytesIO()
        Image.new("RGB", (120, 80), "#223344").save(image, format="JPEG")
        encoded = base64.b64encode(image.getvalue()).decode("ascii")
        result = client.post(f"/api/node/tasks/{task['id']}/decide", headers=headers, json={
            "request_id": "ollama-request", "base64_image": encoded,
            "resolution": {"width": 120, "height": 80},
        })
        assert result.status_code == 200
        assert result.json()["action_type"] == "task_completed"

    assert client_options["base_url"] == "http://localhost:11434/v1"
    assert client_options["timeout"] == 180.0
    assert http_options["timeout"].read == 180.0
    assert http_options["timeout"].connect == 10.0
    request = completion_requests[0]
    image_parts = [part for message in request["messages"] if isinstance(message.get("content"), list)
                   for part in message["content"] if part.get("type") == "image_url"]
    assert len(image_parts) == 1
    assert "detail" not in image_parts[0]["image_url"]

    def assert_clean_schema(value):
        if isinstance(value, dict):
            assert "title" not in value and "default" not in value
            for nested in value.values():
                assert_clean_schema(nested)
        elif isinstance(value, list):
            for nested in value:
                assert_clean_schema(nested)

    assert_clean_schema(request["tools"])


def test_server_settings_save_api_key_only_to_server_files(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from visual_driver import web_panel

    monkeypatch.setenv("ADMIN_USERNAME", "settings-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "settings-test-password")
    monkeypatch.setenv("MODEL_NAME", "before-test-model")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://before-test.example/v1")
    monkeypatch.setattr(web_panel, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(web_panel, "load_api_key", lambda: (tmp_path / "api.key").read_text().strip()
                        if (tmp_path / "api.key").exists() else None)
    engine = create_engine("sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with TestClient(web_panel.create_app(engine)) as client:
        auth = ("settings-admin", "settings-test-password")
        saved = client.put("/api/settings", auth=auth, json={
            "model_name": "vision-test-model",
            "fallback_model_name": "gemini-3.5-flash-lite",
            "openai_base_url": "https://vlm.example.test/v1",
            "api_key": "server-secret-test-key",
        })
        assert saved.status_code == 200
        assert saved.json() == {
            "model_name": "vision-test-model",
            "fallback_model_name": "gemini-3.5-flash-lite",
            "openai_base_url": "https://vlm.example.test/v1",
            "api_key_configured": True,
            "max_steps": 200,
        }
        assert (tmp_path / "api.key").read_text().strip() == "server-secret-test-key"
        assert "OPENAI_API_KEY" not in (tmp_path / ".env").read_text()
        assert 'FALLBACK_MODEL_NAME="gemini-3.5-flash-lite"' in (tmp_path / ".env").read_text()
        assert oct((tmp_path / "api.key").stat().st_mode & 0o777) == "0o600"


def test_model_region_error_is_explained_for_admin():
    from visual_driver.web_panel import _model_error_body, _model_error_detail

    provider_error = SimpleNamespace(
        response=SimpleNamespace(
            status_code=400,
            text='[{"error":{"message":"User location is not supported for the API use."}}]',
            json=lambda: [{"error": {
                "code": 400,
                "message": "User location is not supported for the API use.",
                "status": "FAILED_PRECONDITION",
            }}],
        ),
        status_code=400,
    )
    detail = _model_error_detail(provider_error)
    assert "регион пользователя не поддерживается" in detail
    assert "endpoint" in detail
    assert "User location is not supported" in _model_error_body(provider_error)


def test_vlm_uses_existing_telegram_proxy_as_fallback(monkeypatch):
    from visual_driver.web_panel import _configured_vlm_proxy

    for name in ("VLM_PROXY", "OPENAI_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "TELEGRAM_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TELEGRAM_PROXY", "proxy-user:proxy-pass@proxy.example:9000")
    assert _configured_vlm_proxy() == "http://proxy-user:proxy-pass@proxy.example:9000"
    monkeypatch.setenv("VLM_PROXY", "socks5://vlm-proxy.example:1080")
    assert _configured_vlm_proxy() == "socks5://vlm-proxy.example:1080"
