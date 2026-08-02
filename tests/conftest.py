import pytest


@pytest.fixture(autouse=True)
def isolated_learn_home(tmp_path, monkeypatch):
    """Every test gets its own history so nothing touches the real one."""
    monkeypatch.setenv("LEARN_HOME", str(tmp_path / "learn"))
    yield
