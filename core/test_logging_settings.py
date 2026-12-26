"""Console-only logging and single AUTH_USER_MODEL settings tests.

Each settings test imports `core.settings` in a fresh subprocess so module-level
side effects and logging configuration are checked without mutating the test process.
"""
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent

CLEAR_KEYS = [
    "DJANGO_ENV",
    "SECRET_KEY",
]

ENV_CASES = [
    pytest.param({"DJANGO_ENV": "development"}, id="development"),
    pytest.param(
        {
            "DJANGO_ENV": "production",
            "SECRET_KEY": "synthetic-prod-secret-key-for-logging-test",
        },
        id="production",
    ),
]

IMPORT_WITHOUT_MKDIR = """
import json
import os
from pathlib import Path


def _forbid_mkdir(*args, **kwargs):
    raise AssertionError(f"core.settings must not create directories on import: {args!r}")


os.makedirs = _forbid_mkdir
os.mkdir = _forbid_mkdir
Path.mkdir = _forbid_mkdir

import core.settings as s

print(json.dumps({
    "has_log_dir": hasattr(s, "LOG_DIR"),
    "has_log_file": hasattr(s, "LOG_FILE"),
    "auth_user_model": s.AUTH_USER_MODEL,
}))
"""

INSPECT_HANDLERS = """
import json
import logging
import logging.config
import sys
from django.utils.module_loading import import_string

import core.settings as s
from utils.logger import TracebackFormatter

logging.config.dictConfig(s.LOGGING)

logging.getLogger().info("root-console-check")
logging.getLogger("django").info("django-console-check")
logging.getLogger("django.request").error("request-console-check")

handler_info = {}
for name, cfg in s.LOGGING["handlers"].items():
    cls = import_string(cfg["class"]) if isinstance(cfg["class"], str) else cfg["class"]
    handler_info[name] = {
        "class": cfg["class"],
        "is_stream_handler": issubclass(cls, logging.StreamHandler),
        "is_file_handler": issubclass(cls, logging.FileHandler),
        "has_filename": "filename" in cfg,
        "level": cfg.get("level"),
        "formatter": cfg.get("formatter"),
    }

logger_handlers = {}
for logger_name in ("", "django", "django.request"):
    logger = logging.getLogger(logger_name)
    logger_handlers[logger_name or "root"] = [
        {
            "type": type(h).__name__,
            "is_stream_handler": isinstance(h, logging.StreamHandler),
            "is_file_handler": isinstance(h, logging.FileHandler),
            "stream_is_stdio": getattr(h, "stream", None) in (sys.stdout, sys.stderr),
        }
        for h in logger.handlers
    ]

print(json.dumps({
    "detailed_formatter_is_traceback": (
        s.LOGGING["formatters"]["detailed"]["()"] is TracebackFormatter
    ),
    "handlers": handler_info,
    "root": s.LOGGING["root"],
    "loggers": s.LOGGING["loggers"],
    "runtime_handlers": logger_handlers,
}))
"""


def run_settings_script(
    script: str, env_overrides: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in CLEAR_KEYS}
    env["PYTHON_DOTENV_DISABLED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{BACKEND_DIR}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else str(BACKEND_DIR)
    )
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("env_overrides", ENV_CASES)
def test_importing_settings_creates_no_log_directory_or_files(
    env_overrides: dict[str, str], tmp_path: Path
):
    result = run_settings_script(IMPORT_WITHOUT_MKDIR, env_overrides, cwd=tmp_path)
    assert result.returncode == 0, result.stderr

    assert not (BACKEND_DIR / "logs").exists()
    assert list(BACKEND_DIR.glob("*.log")) == []
    assert list(tmp_path.iterdir()) == []

    data = json.loads(result.stdout)
    assert data["has_log_dir"] is False
    assert data["has_log_file"] is False
    assert data["auth_user_model"] == "account.User"


@pytest.mark.parametrize("env_overrides", ENV_CASES)
def test_logging_handlers_stream_to_console_without_file_handlers(
    env_overrides: dict[str, str], tmp_path: Path
):
    result = run_settings_script(INSPECT_HANDLERS, env_overrides, cwd=tmp_path)
    assert result.returncode == 0, result.stderr

    data = json.loads(result.stdout)
    assert data["detailed_formatter_is_traceback"] is True

    for name, info in data["handlers"].items():
        assert info["is_stream_handler"] is True, name
        assert info["is_file_handler"] is False, name
        assert info["has_filename"] is False, name
    assert set(data["handlers"].keys()) == {"console"}
    assert data["handlers"]["console"]["level"] == "INFO"
    assert data["handlers"]["console"]["formatter"] == "detailed"

    assert data["root"] == {"handlers": ["console"], "level": "INFO"}
    assert data["loggers"] == {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
    }

    for logger_name, handlers in data["runtime_handlers"].items():
        assert handlers, logger_name
        for handler in handlers:
            assert handler["is_stream_handler"] is True, logger_name
            assert handler["is_file_handler"] is False, logger_name
            assert handler["stream_is_stdio"] is True, logger_name

    combined_output = result.stdout + result.stderr
    assert "root-console-check" in combined_output
    assert "django-console-check" in combined_output
    assert "request-console-check" in combined_output

    assert not (BACKEND_DIR / "logs").exists()
    assert list(BACKEND_DIR.glob("*.log")) == []
    assert list(tmp_path.iterdir()) == []


def test_auth_user_model_is_defined_once():
    source = (BACKEND_DIR / "core" / "settings.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "AUTH_USER_MODEL"
            for target in node.targets
        )
    ]
    assert len(assignments) == 1
    assert ast.literal_eval(assignments[0].value) == "account.User"
