"""Every class path in the provider registry must import.

Providers are resolved lazily by name, so a typo in the registry would otherwise
only show up when production selects that provider.
"""
import importlib.util

import pytest

from integrations import registry



def _missing(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is None
    except ModuleNotFoundError:  # a parent package is missing
        return True


# Class path prefix -> (module that is known to be absent, why). Each skip ends
# by itself once the module can be found.
_KNOWN_MISSING = {
    "integrations.embeddings.": (
        "integrations.embeddings", "integrations/embeddings/ was never committed",
    ),
    "integrations.analytics.ga4.": (
        "google.analytics.data_v1beta", "google-analytics-data is not a dependency in pyproject.toml",
    ),
}


def _cases():
    for kind, providers in registry._PROVIDERS.items():
        for name, dotted in providers.items():
            marks = [
                pytest.mark.skipif(_missing(module), reason=f"known missing: {why} ({dotted})")
                for prefix, (module, why) in _KNOWN_MISSING.items()
                if dotted.startswith(prefix)
            ]
            yield pytest.param(dotted, id=f"{kind}-{name}", marks=marks)


@pytest.mark.parametrize("dotted", list(_cases()))
def test_provider_class_path_imports(dotted):
    assert isinstance(registry._import_class(dotted), type)
