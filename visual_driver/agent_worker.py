"""Outbound worker that runs GUI tasks assigned by the central control plane."""

from __future__ import annotations

import json
import logging
import os
import socket
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from .driver import VisualDriver
from .schemas import TaskCompleted, parse_action

PROJECT_ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


class ControlPlaneClient:
    """Authenticated HTTP client with a local durable event outbox."""

    def __init__(self, base_url: str, token: str, node_name: str, outbox_dir: Path) -> None:
        self.node_name = node_name
        self.outbox_dir = outbox_dir
        self.outbox_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.outbox_dir, 0o700)
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(360.0, connect=10.0),
        )

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else None

    def register(self) -> None:
        self.request("POST", "/api/agents/register", json={
            "node_name": self.node_name,
            "hostname": socket.gethostname(),
            "version": "1.0.0",
            "capabilities": {"x11": True, "screenshots": True},
        })
        logger.info("Registered node %s with the control plane", self.node_name)

    def post_event(self, task_id: str, event: dict[str, Any]) -> None:
        try:
            self.request("POST", f"/api/agent/jobs/{task_id}/events", json=event)
        except Exception:
            logger.warning("Control plane unavailable; buffering task event", exc_info=True)
            self._append_outbox(task_id, event)

    def post_action_result(self, task_id: str, result: dict[str, Any]) -> None:
        try:
            self.request("POST", f"/api/node/tasks/{task_id}/result", json=result)
        except Exception:
            logger.warning("Control plane unavailable; buffering action result", exc_info=True)
            self._append_outbox(task_id, {"_outbox_target": "action_result", "payload": result})

    def _append_outbox(self, task_id: str, event: dict[str, Any]) -> None:
        path = self.outbox_dir / f"{task_id}.jsonl"
        descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as output:
            output.write(json.dumps(event, ensure_ascii=False) + "\n")

    def flush_outbox(self) -> bool:
        for path in sorted(self.outbox_dir.glob("*.jsonl")):
            try:
                task_id = path.stem
                lines = path.read_text(encoding="utf-8").splitlines()
                for line in lines:
                    event = json.loads(line)
                    if event.get("_outbox_target") == "action_result":
                        self.request("POST", f"/api/node/tasks/{task_id}/result", json=event["payload"])
                    else:
                        self.request("POST", f"/api/agent/jobs/{task_id}/events", json=event)
                path.unlink()
                logger.info("Flushed buffered events for task %s", task_id)
            except Exception:
                logger.warning("Outbox still pending at %s", path.name, exc_info=True)
                return False
        return True

    def close(self) -> None:
        self.client.close()


def _finish(client: ControlPlaneClient, task_id: str, status: str, summary: str) -> None:
    try:
        client.request("POST", f"/api/node/tasks/{task_id}/complete", json={
            "status": status,
            "summary": summary,
        })
    except Exception:
        logger.exception("Could not report final status for task %s", task_id)


def process_task(client: ControlPlaneClient, task: dict[str, Any]) -> None:
    """Capture the node display and execute decisions made by the central server."""
    task_id = task["id"]
    try:
        driver = VisualDriver()
    except Exception as exc:
        _finish(client, task_id, "error", f"Could not initialize local display driver: {exc}")
        return
    if task.get("operation") == "click":
        try:
            driver.click(task["x"], task["y"], coord_mode="norm_1000")
            _finish(client, task_id, "completed", f"Clicked at normalized ({task['x']}, {task['y']})")
        except Exception as exc:
            _finish(client, task_id, "error", str(exc))
        return
    if task.get("operation") == "screenshot":
        try:
            screenshot = driver.capture_screen(draw_grid=False, draw_cursor=False)
            client.post_event(task_id, {
                "step_num": 1, "event_type": "step_start",
                "screenshot_base64": screenshot["base64_image"],
            })
            while not client.flush_outbox():
                time.sleep(3)
            _finish(client, task_id, "completed", "Screenshot captured")
        except Exception as exc:
            _finish(client, task_id, "error", str(exc))
        return
    try:
        last_tool_result: Any = None
        limit = int(task.get("max_steps", 20))
        for step in range(limit):
            screenshot = driver.capture_screen()
            request_id = str(uuid.uuid4())
            while True:
                try:
                    decision = client.request("POST", f"/api/node/tasks/{task_id}/decide", json={
                        "request_id": request_id,
                        "base64_image": screenshot["base64_image"],
                        "resolution": {"width": screenshot["original_size"][0], "height": screenshot["original_size"][1]},
                        "last_tool_result": last_tool_result,
                    })
                    break
                except KeyboardInterrupt:
                    raise
                except Exception:
                    logger.warning("Could not reach control plane for task %s; retrying", task_id, exc_info=True)
                    time.sleep(3)
            action_type = decision["action_type"]
            if action_type == "task_stopped":
                _finish(client, task_id, "stopped", decision.get("summary", "Stopped by administrator"))
                return
            if action_type == "task_completed":
                _finish(client, task_id, "completed", decision.get("summary", "Task completed"))
                return
            if action_type == "task_error":
                _finish(client, task_id, "error", decision.get("summary", "Server model error"))
                return
            action = parse_action(action_type, decision["arguments"])
            if isinstance(action, TaskCompleted):
                _finish(client, task_id, "completed", action.summary)
                return
            try:
                last_tool_result = driver.execute_action(action)
            except Exception as exc:
                logger.warning("Action %s failed on node: %s", action_type, exc)
                last_tool_result = {"error": str(exc), "instruction": "Adjust the action and retry."}
            client.post_action_result(task_id, {
                "step_num": decision["step_num"],
                "action_type": action_type,
                "arguments": decision["arguments"],
                "result": last_tool_result,
            })
            while not client.flush_outbox():
                time.sleep(3)
        _finish(client, task_id, "error", f"Reached step limit ({limit}) without task completion")
    except Exception as exc:
        logger.exception("Task %s failed on node", task_id)
        _finish(client, task_id, "error", str(exc))
    finally:
        client.flush_outbox()


def run_worker() -> None:
    """Register this node and poll the central queue until interrupted."""
    node_env = PROJECT_ROOT / ".env.node"
    load_dotenv(node_env if node_env.exists() else PROJECT_ROOT / ".env")
    base_url = os.getenv("SERVER_URL", os.getenv("CONTROL_PLANE_URL", "")).strip()
    token = os.getenv("AGENT_NODE_TOKEN", "").strip()
    node_name = os.getenv("AGENT_NODE_NAME", "").strip() or socket.gethostname()
    if not base_url or not token:
        raise RuntimeError("Set SERVER_URL and AGENT_NODE_TOKEN in .env.node")
    client = ControlPlaneClient(
        base_url, token, node_name,
        Path(os.getenv("LOCAL_OUTBOX_PATH", str(PROJECT_ROOT / "data" / "outbox"))),
    )
    poll_interval = max(1.0, float(os.getenv("AGENT_POLL_INTERVAL_SEC", "3")))
    try:
        client.register()
        while True:
            client.flush_outbox()
            try:
                task = client.request("GET", "/api/node/poll")
                if task:
                    logger.info("Claimed task %s", task["id"])
                    process_task(client, task)
                else:
                    time.sleep(poll_interval)
            except KeyboardInterrupt:
                raise
            except Exception:
                logger.exception("Control plane poll failed; retrying")
                time.sleep(min(30.0, poll_interval * 3))
    finally:
        client.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run_worker()
