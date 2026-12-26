"""Production logging goes to stdout or stderr, never to files (#6)."""
import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent

INSPECT_LOGGING = """
import json, logging, logging.config, os, sys

def refuse(path, *args, **kwargs):
    raise AssertionError(f"settings created a directory: {path}")

os.makedirs = os.mkdir = refuse
from core import settings

logging.config.dictConfig(settings.LOGGING)
loggers = [logging.getLogger(name) for name in ("", *settings.LOGGING["loggers"])]
print(json.dumps({
    logger.name: [getattr(h, "stream", None) in (sys.stdout, sys.stderr)
                  and not isinstance(h, logging.FileHandler) for h in logger.handlers]
    for logger in loggers
}))
"""


def test_production_logs_only_to_the_console():
    result = subprocess.run(
        [sys.executable, "-c", INSPECT_LOGGING],
        cwd=BACKEND_DIR,
        env={
            **os.environ,
            "PYTHON_DOTENV_DISABLED": "1",
            "DJANGO_ENV": "production",
            "SECRET_KEY": "synthetic-production-secret-for-logging-test",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    console_only = json.loads(result.stdout)
    assert console_only.keys() >= {"root", "django", "django.request"}
    for name, handlers in console_only.items():
        assert handlers and all(handlers), name
