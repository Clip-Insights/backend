"""The checked-in OpenAPI document: deterministic generation and rendering.

`contracts/openapi/v1/openapi.json` is `render(build_schema())`. Regenerate it with
`./scripts/test-backend --export-openapi`, which runs inside the isolated test
container. tests/contracts/test_openapi.py fails when the tracked file is stale.
"""
import json
from typing import Any

from drf_spectacular.generators import SchemaGenerator

SCHEMA_PATH = "contracts/openapi/v1/openapi.json"


def build_schema() -> dict[str, Any]:
    return SchemaGenerator().get_schema(request=None, public=True)


def render(schema: dict[str, Any]) -> str:
    """Stable bytes: sorted keys, two-space indent, trailing newline."""
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
