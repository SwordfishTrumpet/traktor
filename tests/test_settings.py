"""Tests for settings module."""

import os
from unittest.mock import patch

from traktor import settings


class TestSettings:
    """Tests for settings configuration."""

    def test_docker_mode_parsing_true(self):
        """Test DOCKER_MODE=true parsing."""
        with patch.dict(os.environ, {"DOCKER_MODE": "true"}, clear=False):
            # Reload settings to pick up new env var
            import importlib

            importlib.reload(settings)
            assert settings.DOCKER_MODE is True

    def test_docker_mode_parsing_false(self):
        """Test DOCKER_MODE=false parsing."""
        with patch.dict(os.environ, {"DOCKER_MODE": "false"}, clear=False):
            import importlib

            importlib.reload(settings)
            assert settings.DOCKER_MODE is False

    def test_docker_mode_parsing_case_insensitive(self):
        """Test DOCKER_MODE case insensitivity."""
        with patch.dict(os.environ, {"DOCKER_MODE": "TRUE"}, clear=False):
            import importlib

            importlib.reload(settings)
            assert settings.DOCKER_MODE is True

    def test_traktor_workers_parsing(self):
        """Test TRAKTOR_WORKERS parsing."""
        with patch.dict(os.environ, {"TRAKTOR_WORKERS": "16"}, clear=False):
            import importlib

            importlib.reload(settings)
            assert settings.MAX_WORKERS == 16

    def test_traktor_workers_default(self):
        """Test TRAKTOR_WORKERS default value."""
        # Ensure env var is not set
        env_without_workers = {k: v for k, v in os.environ.items() if k != "TRAKTOR_WORKERS"}
        with patch.dict(os.environ, env_without_workers, clear=True):
            import importlib

            importlib.reload(settings)
            assert settings.MAX_WORKERS == 8  # Default value

    def test_path_resolution_local_mode(self):
        """Test path resolution in local mode."""
        with patch.dict(os.environ, {"DOCKER_MODE": "false"}, clear=False):
            import importlib

            importlib.reload(settings)
            # In local mode, paths should be in home directory
            assert "~/.traktor" in str(settings.CACHE_DIR) or ".traktor" in str(settings.CACHE_DIR)

    def test_path_resolution_docker_mode(self):
        """Test path resolution in Docker mode."""
        with patch.dict(os.environ, {"DOCKER_MODE": "true"}, clear=False):
            import importlib

            importlib.reload(settings)
            # In Docker mode, paths should be under /data
            assert "/data" in str(settings.CACHE_DIR)
            assert "/data" in str(settings.LOG_FILE)

    def test_cache_ttl_settings(self):
        """Test that cache TTL settings are defined."""
        # Check constants exist without reloading settings
        assert hasattr(settings, "CACHE_MAX_AGE_HOURS")
        assert settings.CACHE_MAX_AGE_HOURS == 24

    def test_ensure_dirs_function(self, tmp_path):
        """Test ensure_dirs creates directories."""
        # Mock settings to use temp directory
        test_cache_dir = tmp_path / "test_cache"
        test_config_file = tmp_path / "test_config.json"

        with patch.object(settings, "CACHE_DIR", test_cache_dir):
            with patch.object(settings, "CONFIG_FILE", test_config_file):
                with patch.object(settings, "LOG_FILE", tmp_path / "test.log"):
                    settings.ensure_dirs()
                    assert test_cache_dir.exists()
                    assert test_cache_dir.is_dir()

    def test_traktor_max_memory_mb_default(self):
        """Test TRAKTOR_MAX_MEMORY_MB default value."""
        env_without = {k: v for k, v in os.environ.items() if k != "TRAKTOR_MAX_MEMORY_MB"}
        with patch.dict(os.environ, env_without, clear=True):
            import importlib

            importlib.reload(settings)
            assert settings.TRAKTOR_MAX_MEMORY_MB == 512

    def test_traktor_max_memory_mb_custom(self):
        """Test TRAKTOR_MAX_MEMORY_MB custom value."""
        with patch.dict(os.environ, {"TRAKTOR_MAX_MEMORY_MB": "1024"}, clear=False):
            import importlib

            importlib.reload(settings)
            assert settings.TRAKTOR_MAX_MEMORY_MB == 1024

    def test_env_file_is_the_file_the_loader_opened(self, tmp_path, monkeypatch):
        """ENV_FILE names the file the tokens came from, not a guess (issue #103)."""
        import importlib

        (tmp_path / ".env").write_text("TRAKT_CLIENT_ID=abc\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        importlib.reload(settings)

        assert settings.ENV_FILE == (tmp_path / ".env").resolve()


class TestTokenStoreResolution:
    """The token store the client clears is the one settings loaded (#103)."""

    def test_clear_tokens_rewrites_the_configured_env_file(self, tmp_path, monkeypatch):
        from traktor import clients

        env_file = tmp_path / "checkout" / ".env"
        env_file.parent.mkdir()
        env_file.write_text(
            "TRAKT_ACCESS_TOKEN=stale-access-value\nTRAKT_REFRESH_TOKEN=stale-refresh-value\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(clients, "ENV_FILE", env_file)

        auth = clients.TraktAuth()
        auth.clear_tokens("refresh was rejected by Trakt")

        text = env_file.read_text(encoding="utf-8")
        assert "TRAKT_ACCESS_TOKEN" not in text
        assert "TRAKT_REFRESH_TOKEN" not in text


def test_a_non_positive_backup_retention_keeps_the_default():
    """0 deleted every snapshot and -1 the new one (issue #146)."""
    with patch.dict(os.environ, {"TRAKTOR_MAX_BACKUPS": "0"}, clear=False):
        assert settings._parse_positive_env("TRAKTOR_MAX_BACKUPS", 10, int) == 10

    with patch.dict(os.environ, {"TRAKTOR_MAX_BACKUPS": "-1"}, clear=False):
        assert settings._parse_positive_env("TRAKTOR_MAX_BACKUPS", 10, int) == 10


class TestConfiguredBackupRetention:
    """The shipped retention setting is read through the positive-number guard (#146)."""

    def test_the_configured_value_matches_the_guard(self, monkeypatch):
        monkeypatch.setenv("TRAKTOR_MAX_BACKUPS", "4")

        assert settings._parse_positive_env("TRAKTOR_MAX_BACKUPS", 10, int) == 4
        assert settings.TRAKTOR_MAX_BACKUPS >= 1


def test_ensure_dirs_restricts_the_env_token_store(tmp_path, monkeypatch):
    """`cp .env.example .env` left the tokens readable by every account (#161)."""
    import stat

    env_file = tmp_path / ".env"
    env_file.write_text("TRAKT_ACCESS_TOKEN=secret-value\n", encoding="utf-8")
    env_file.chmod(0o644)
    monkeypatch.setattr(settings, "ENV_FILE", env_file)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(settings, "LOG_FILE", tmp_path / "logs" / "traktor.log")

    settings.ensure_dirs()

    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
