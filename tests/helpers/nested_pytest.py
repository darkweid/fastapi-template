import os

from tests.contract.redis.backends import REAL_INSTANCE_FLAG


def nested_pytest_env(**overrides: str) -> dict[str, str]:
    """The environment for a pytest run started from inside a test.

    PYTEST_ADDOPTS and the PYTEST_XDIST_* variables of the outer run would change
    what the nested one collects, and REDIS_TEST_INSTANCE vouches for the outer
    run's Redis only.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"PYTEST_ADDOPTS", REAL_INSTANCE_FLAG}
        and not name.startswith("PYTEST_XDIST_")
    }
    return {**env, "TESTING": "true", **overrides}
