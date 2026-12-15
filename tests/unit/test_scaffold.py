import importlib
import sys

import pytest

PACKAGES = ["agent", "auth", "tools", "tools.shared", "rules", "ingest", "seed", "evals"]


def test_python_version() -> None:
    assert sys.version_info >= (3, 12)


@pytest.mark.parametrize("name", PACKAGES)
def test_package_imports(name: str) -> None:
    assert importlib.import_module(name) is not None
