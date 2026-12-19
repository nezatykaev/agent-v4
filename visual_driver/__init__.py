"""Инструменты для визуального управления рабочим столом Ubuntu."""

import os
from pathlib import Path

from dotenv import load_dotenv

project_root = Path(__file__).resolve().parent.parent
node_env = project_root / ".env.node"
load_dotenv(node_env if node_env.exists() else project_root / ".env")

os.environ.setdefault("DISPLAY", ":1")
os.environ.setdefault("XAUTHORITY", os.path.expanduser("~/.Xauthority"))

__all__ = ["VisualDriver", "ActionExecutionError", "DisplayServerError"]


def __getattr__(name: str):
    """Load GUI dependencies only when the desktop driver is requested."""
    if name == "VisualDriver":
        from .driver import VisualDriver
        return VisualDriver
    if name in {"ActionExecutionError", "DisplayServerError"}:
        from . import exceptions
        return getattr(exceptions, name)
    raise AttributeError(name)
