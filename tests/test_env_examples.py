"""The .env example files load as a real .env (SVC-554)."""

from pathlib import Path

import pytest

from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "name", [".env.example", ".env.staging.example", ".env.production.example"]
)
def test_settings_load_from_the_example_file(name):
    """FAILURE CAUGHT: a setting removed from Settings but left in an example
    file. pydantic-settings refuses unknown keys in a .env file, so a new
    developer who copies the example gets a backend that won't start."""
    Settings(_env_file=REPO_ROOT / name)
