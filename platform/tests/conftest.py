"""Shared pytest CLI options for Lumora v4 tests."""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--ui-clients",
        action="store_true",
        default=False,
        help="Run real TypeScript API client integration",
    )
    parser.addoption(
        "--live-coding",
        action="store_true",
        default=False,
        help="Explicitly allow bounded paid coding-agent tests",
    )
    parser.addoption(
        "--strict-sandbox-filesystem",
        action="store_true",
        default=False,
        help="Additionally require Landlock filesystem enforcement on a capable Linux host",
    )
