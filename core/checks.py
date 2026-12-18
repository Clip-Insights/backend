"""Django system checks that catch configuration mistakes whenever `manage.py check` runs
(including `./scripts/verify` and deployment checks).

Both checks read configuration only. They never build a provider client and
never touch the network or the database.
"""
from django.conf import settings
from django.core.checks import Error, Tags, register
from django.urls import URLPattern, URLResolver, get_resolver

from integrations import registry


def declared_throttle_scopes(patterns=None) -> dict[str, str]:
    """Map each throttle scope declared on a routed view class to the view's dotted name."""
    if patterns is None:
        patterns = get_resolver().url_patterns
    scopes: dict[str, str] = {}
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            scopes.update({s: v for s, v in declared_throttle_scopes(pattern.url_patterns).items() if s not in scopes})
        elif isinstance(pattern, URLPattern):
            view_class = getattr(pattern.callback, "cls", None) or getattr(pattern.callback, "view_class", None)
            scope = getattr(view_class, "throttle_scope", None)
            if scope:
                scopes.setdefault(scope, f"{view_class.__module__}.{view_class.__qualname__}")
    return scopes


@register(Tags.urls)
def check_throttle_scopes(app_configs, **kwargs):
    rates = getattr(settings, "API_THROTTLE_RATES", {})
    return [
        Error(
            f"{view} declares throttle_scope {scope!r} with no entry in settings.API_THROTTLE_RATES.",
            hint="Add a rate for the scope in core/settings.py, or fix the scope name.",
            id="core.E002",
        )
        for scope, view in sorted(declared_throttle_scopes().items())
        if scope not in rates
    ]


@register(Tags.compatibility)
def check_provider_names(app_configs, **kwargs):
    return [
        Error(
            f"Unknown provider: {problem}.",
            hint="Fix the environment variable or register the provider in integrations/registry.py.",
            id="core.E001",
        )
        for problem in registry.invalid_providers()
    ]
