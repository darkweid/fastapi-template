import os

from src.main.config import CacheConfig


def test_config_env_is_hidden_from_the_unit_suite() -> None:
    """Keeps the unit tests independent of the developer's shell."""
    assert "DEBUG" not in os.environ
    assert "CACHE_DEFAULT_TTL" not in os.environ
    # TESTING survives: it is what points get_settings() at .env.test.
    assert os.environ.get("TESTING") == "true"


def test_a_section_built_directly_ignores_a_shell_value() -> None:
    assert CacheConfig().CACHE_DEFAULT_TTL == 60
