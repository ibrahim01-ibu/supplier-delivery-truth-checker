"""Pytest configuration: isolates all automated tests on a disposable test_suite.db
so the user's production/smoke-test truth_checker.db is never altered or wiped.
"""
import os
from pathlib import Path
import pytest

TEST_DB_PATH = Path(__file__).resolve().parents[1] / "test_suite.db"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH.as_posix()}"
os.environ["DISABLE_DEMO_SEED"] = "1"
os.environ.pop("GROQ_API_KEY", None)


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_db():
    yield
    try:
        from backend.main import engine
        engine.dispose()
    except Exception:
        pass
    if TEST_DB_PATH.exists():
        try:
            TEST_DB_PATH.unlink()
        except OSError:
            pass
