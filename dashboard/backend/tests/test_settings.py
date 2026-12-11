"""Dashboard settings must tolerate a project .env shared with docker compose."""

from app.config import Settings


def test_settings_ignore_unrelated_env_file_keys(tmp_path, monkeypatch):
    # `pyworkflow setup` keeps generated credentials in the project's .env,
    # which the dashboard container also sees as its working directory.
    (tmp_path / ".env").write_text(
        "PYWORKFLOW_REDIS_PASSWORD=generated\nPOSTGRES_PASSWORD=other\nDASHBOARD_PORT=9999\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)

    settings = Settings()

    assert settings.port == 9999
    assert not hasattr(settings, "redis_password")
