from typing import Any

from rest_framework.request import Request


def body_fields(request: Request) -> dict[str, Any]:
    """The fields of the request body. A JSON body that is not an object has none."""
    return request.data if isinstance(request.data, dict) else {}
