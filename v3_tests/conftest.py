"""Install the CLI suite's offline guard before collecting monitor tests."""
from tests.conftest import pytest_sessionfinish, pytest_sessionstart

__all__ = ["pytest_sessionstart", "pytest_sessionfinish"]
