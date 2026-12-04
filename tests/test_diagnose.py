"""Tests for the diagnose module."""

from unittest.mock import MagicMock, Mock, patch

import pytest

from traktor import diagnose


class TestCheckResult:
    """Tests for CheckResult dataclass."""

    def test_check_result_creation(self):
        """Test creating a CheckResult."""
        result = diagnose.CheckResult(
            name="Test Check",
            status="pass",
            message="Everything is fine",
            details="Additional details",
            suggestions=["Do this", "Do that"],
        )

        assert result.name == "Test Check"
        assert result.status == "pass"
        assert result.message == "Everything is fine"
        assert result.details == "Additional details"
        assert result.suggestions == ["Do this", "Do that"]


class TestDiagnoseCommand:
    """Tests for DiagnoseCommand."""

    @pytest.fixture
    def diagnose_cmd(self):
        """Create a DiagnoseCommand instance."""
        return diagnose.DiagnoseCommand()

    def test_init(self, diagnose_cmd):
        """Test DiagnoseCommand initialization."""
        assert diagnose_cmd.results == []
        assert diagnose_cmd.has_failures is False
        assert diagnose_cmd.has_warnings is False

    def test_add_result_pass(self, diagnose_cmd):
        """Test adding a passing result."""
        diagnose_cmd._add_result("Test", "pass", "Good")

        assert len(diagnose_cmd.results) == 1
        assert diagnose_cmd.results[0].name == "Test"
        assert diagnose_cmd.results[0].status == "pass"
        assert diagnose_cmd.has_failures is False
        assert diagnose_cmd.has_warnings is False

    def test_add_result_fail(self, diagnose_cmd):
        """Test adding a failing result."""
        diagnose_cmd._add_result("Test", "fail", "Bad", suggestions=["Fix it"])

        assert len(diagnose_cmd.results) == 1
        assert diagnose_cmd.results[0].status == "fail"
        assert diagnose_cmd.has_failures is True
        assert diagnose_cmd.has_warnings is False

    def test_add_result_warn(self, diagnose_cmd):
        """Test adding a warning result."""
        diagnose_cmd._add_result("Test", "warn", "Caution")

        assert len(diagnose_cmd.results) == 1
        assert diagnose_cmd.results[0].status == "warn"
        assert diagnose_cmd.has_failures is False
        assert diagnose_cmd.has_warnings is True

    def test_generate_summary(self, diagnose_cmd):
        """Test summary generation."""
        diagnose_cmd._add_result("Pass 1", "pass", "OK")
        diagnose_cmd._add_result("Pass 2", "pass", "OK")
        diagnose_cmd._add_result("Warn 1", "warn", "Caution")
        diagnose_cmd._add_result("Fail 1", "fail", "Error")

        summary = diagnose_cmd._generate_summary()

        assert summary["total"] == 4
        assert summary["passed"] == 2
        assert summary["warnings"] == 1
        assert summary["failures"] == 1
        assert summary["healthy"] is False
        assert len(summary["results"]) == 4

    @patch("traktor.diagnose.sys.version_info")
    def test_check_environment_python_version_pass(self, mock_version, diagnose_cmd):
        """Test Python version check (passing)."""
        mock_version.major = 3
        mock_version.minor = 10
        mock_version.micro = 0

        diagnose_cmd._check_environment()

        python_checks = [r for r in diagnose_cmd.results if "Python Version" in r.name]
        assert len(python_checks) == 1
        assert python_checks[0].status == "pass"

    @patch("traktor.diagnose.sys.version_info")
    def test_check_environment_python_version_fail(self, mock_version, diagnose_cmd):
        """Test Python version check (failing)."""
        mock_version.major = 3
        mock_version.minor = 7
        mock_version.micro = 0

        diagnose_cmd._check_environment()

        python_checks = [r for r in diagnose_cmd.results if "Python Version" in r.name]
        assert len(python_checks) == 1
        assert python_checks[0].status == "fail"
        assert "3.10" in python_checks[0].suggestions[0]

    @patch("traktor.diagnose.sys.version_info")
    def test_check_environment_reports_39_as_unsupported(self, mock_version, diagnose_cmd):
        """The project requires 3.10, so a 3.9 interpreter is not supported (issue #85)."""
        mock_version.major = 3
        mock_version.minor = 9
        mock_version.micro = 7

        diagnose_cmd._check_environment()

        python_checks = [r for r in diagnose_cmd.results if "Python Version" in r.name]
        assert python_checks[0].status == "fail"
        assert "3.9.7" in python_checks[0].message

    def test_check_environment_dependencies(self, diagnose_cmd):
        """Test dependency checks."""
        diagnose_cmd._check_environment()

        dep_checks = [r for r in diagnose_cmd.results if "Dependency" in r.name]
        # Should check for plexapi, requests, dotenv
        assert len(dep_checks) >= 3

    @patch("traktor.diagnose.TRAKT_CLIENT_ID", "test_id")
    @patch("traktor.diagnose.TRAKT_CLIENT_SECRET", "test_secret")
    def test_check_configuration_trakt_pass(self, diagnose_cmd):
        """Test Trakt credentials check (passing)."""
        diagnose_cmd._check_configuration()

        trakt_checks = [r for r in diagnose_cmd.results if "Trakt Credentials" in r.name]
        assert len(trakt_checks) == 1
        assert trakt_checks[0].status == "pass"

    @patch("traktor.diagnose.TRAKT_CLIENT_ID", None)
    @patch("traktor.diagnose.TRAKT_CLIENT_SECRET", None)
    def test_check_configuration_trakt_fail(self, diagnose_cmd):
        """Test Trakt credentials check (failing)."""
        diagnose_cmd._check_configuration()

        trakt_checks = [r for r in diagnose_cmd.results if "Trakt Credentials" in r.name]
        assert len(trakt_checks) == 1
        assert trakt_checks[0].status == "fail"
        assert len(trakt_checks[0].suggestions) > 0

    @patch("traktor.diagnose.requests.get")
    @patch("traktor.diagnose.TRAKT_CLIENT_ID", "test_id")
    def test_check_connectivity_trakt_pass(self, mock_get, diagnose_cmd):
        """Test Trakt API connectivity check (passing)."""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_get.return_value = mock_response

        diagnose_cmd._check_connectivity()

        trakt_checks = [r for r in diagnose_cmd.results if "Trakt API" in r.name]
        assert len(trakt_checks) == 1
        assert trakt_checks[0].status == "pass"

    @patch("traktor.diagnose.requests.get")
    @patch("traktor.diagnose.TRAKT_CLIENT_ID", "test_id")
    def test_check_connectivity_trakt_401(self, mock_get, diagnose_cmd):
        """Test Trakt API connectivity check (401 response)."""
        mock_response = Mock()
        mock_response.status_code = 401
        mock_get.return_value = mock_response

        diagnose_cmd._check_connectivity()

        trakt_checks = [r for r in diagnose_cmd.results if "Trakt API" in r.name]
        assert len(trakt_checks) == 1
        assert trakt_checks[0].status == "warn"

    @patch("traktor.diagnose.requests.get")
    @patch("traktor.diagnose.TRAKT_CLIENT_ID", "test_id")
    def test_check_connectivity_trakt_connection_error(self, mock_get, diagnose_cmd):
        """Test Trakt API connectivity check (connection error)."""
        import requests

        mock_get.side_effect = requests.exceptions.ConnectionError("No connection")

        diagnose_cmd._check_connectivity()

        trakt_checks = [r for r in diagnose_cmd.results if "Trakt API" in r.name]
        assert len(trakt_checks) == 1
        assert trakt_checks[0].status == "fail"
        assert len(trakt_checks[0].suggestions) > 0

    def test_print_summary_with_failures(self, capsys, diagnose_cmd):
        """Test summary printing with failures."""
        diagnose_cmd._add_result("Fail", "fail", "Error", suggestions=["Fix it"])
        diagnose_cmd._add_result("Pass", "pass", "OK")

        diagnose_cmd.print_summary()

        captured = capsys.readouterr()
        assert "DIAGNOSIS SUMMARY" in captured.out
        assert "Failures: 1" in captured.out
        assert "Not healthy" in captured.out

    def test_print_summary_all_pass(self, capsys, diagnose_cmd):
        """Test summary printing when all checks pass."""
        diagnose_cmd._add_result("Pass 1", "pass", "OK")
        diagnose_cmd._add_result("Pass 2", "pass", "OK")

        diagnose_cmd.print_summary()

        captured = capsys.readouterr()
        assert "All checks passed" in captured.out


class TestRunDiagnosis:
    """Tests for the run_diagnosis function."""

    @patch("traktor.diagnose.DiagnoseCommand")
    def test_run_diagnosis_success(self, mock_cmd_class):
        """Test run_diagnosis when healthy."""
        mock_cmd = MagicMock()
        mock_cmd_class.return_value = mock_cmd
        mock_cmd.run_all_checks.return_value = {
            "failures": 0,
            "warnings": 0,
            "passed": 10,
        }

        result = diagnose.run_diagnosis()

        assert result == 0
        mock_cmd.run_all_checks.assert_called_once()
        mock_cmd.print_summary.assert_called_once()

    @patch("traktor.diagnose.DiagnoseCommand")
    def test_run_diagnosis_with_failures(self, mock_cmd_class):
        """Test run_diagnosis with failures."""
        mock_cmd = MagicMock()
        mock_cmd_class.return_value = mock_cmd
        mock_cmd.run_all_checks.return_value = {
            "failures": 2,
            "warnings": 1,
            "passed": 5,
        }

        result = diagnose.run_diagnosis()

        assert result == 1


class TestDiagnoseCommandCommonIssues:
    """Coverage for _check_common_issues and configuration branches (TODO audit D8)."""

    @pytest.fixture
    def diagnose_cmd(self):
        return diagnose.DiagnoseCommand()

    def test_non_interactive_no_credentials_warns(self, diagnose_cmd, monkeypatch, tmp_path):
        """Non-interactive mode with missing credentials produces a warning."""
        import sys

        monkeypatch.delenv("PLEX_URL", raising=False)
        monkeypatch.delenv("PLEX_TOKEN", raising=False)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(diagnose, "CACHE_DIR", tmp_path / "no-cache")
        monkeypatch.setattr(diagnose, "LOG_FILE", tmp_path / "no-log")
        monkeypatch.setattr(diagnose, "load_config", lambda: {})

        diagnose_cmd._check_common_issues()

        names = {r.name for r in diagnose_cmd.results}
        assert "Non-Interactive Mode" in names
        result = next(r for r in diagnose_cmd.results if r.name == "Non-Interactive Mode")
        assert result.status == "warn"

    def test_non_interactive_with_saved_credentials_passes(
        self, diagnose_cmd, monkeypatch, tmp_path
    ):
        """Non-interactive mode with saved credentials passes."""
        import sys

        monkeypatch.delenv("PLEX_URL", raising=False)
        monkeypatch.delenv("PLEX_TOKEN", raising=False)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(diagnose, "CACHE_DIR", tmp_path / "no-cache")
        monkeypatch.setattr(diagnose, "LOG_FILE", tmp_path / "no-log")
        monkeypatch.setattr(
            diagnose,
            "load_config",
            lambda: {"plex_url": "http://x", "plex_token": "saved-token-value"},
        )
        monkeypatch.setattr(
            diagnose,
            "resolve_plex_credentials",
            lambda args=None: ("http://x", "saved-token-value"),
        )

        diagnose_cmd._check_common_issues()

        result = next(r for r in diagnose_cmd.results if r.name == "Non-Interactive Mode")
        assert result.status == "pass"

    def test_large_cache_warns(self, diagnose_cmd, monkeypatch, tmp_path):
        """Cache over 100MB produces a warning."""
        import sys

        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        big = cache_dir / "big.json"
        # Write 1MB of data
        big.write_bytes(b"x" * (1024 * 1024))
        monkeypatch.setattr(diagnose, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(diagnose, "LOG_FILE", tmp_path / "no-log")

        with patch("traktor.diagnose.os.path.getsize", return_value=200 * 1024 * 1024):
            diagnose_cmd._check_common_issues()

        result = next(r for r in diagnose_cmd.results if r.name == "Cache Size")
        assert result.status == "warn"

    def test_small_cache_passes(self, diagnose_cmd, monkeypatch, tmp_path):
        """Small cache produces a passing result."""
        import sys

        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / "small.json").write_bytes(b"x" * 100)
        monkeypatch.setattr(diagnose, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(diagnose, "LOG_FILE", tmp_path / "no-log")

        diagnose_cmd._check_common_issues()

        result = next(r for r in diagnose_cmd.results if r.name == "Cache Size")
        assert result.status == "pass"

    def test_large_log_warns(self, diagnose_cmd, monkeypatch, tmp_path):
        """Log file over 50MB produces a warning."""
        import sys

        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(diagnose, "CACHE_DIR", tmp_path / "no-cache")
        log_file = tmp_path / "traktor.log"
        # Sparse 60MB file - real size check via stat()
        with open(log_file, "wb") as f:
            f.truncate(60 * 1024 * 1024)
        monkeypatch.setattr(diagnose, "LOG_FILE", log_file)

        diagnose_cmd._check_common_issues()

        result = next(r for r in diagnose_cmd.results if r.name == "Log File Size")
        assert result.status == "warn"

    def test_small_log_passes(self, diagnose_cmd, monkeypatch, tmp_path):
        """Small log file produces a passing result."""
        import sys

        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(diagnose, "CACHE_DIR", tmp_path / "no-cache")
        log_file = tmp_path / "traktor.log"
        log_file.write_bytes(b"x" * 100)
        monkeypatch.setattr(diagnose, "LOG_FILE", log_file)

        diagnose_cmd._check_common_issues()

        result = next(r for r in diagnose_cmd.results if r.name == "Log File Size")
        assert result.status == "pass"

    def test_configuration_partial_trakt_fails(self, diagnose_cmd, monkeypatch, tmp_path):
        """Only one Trakt credential set -> failure."""
        monkeypatch.setattr(diagnose, "TRAKT_CLIENT_ID", "id-only")
        monkeypatch.setattr(diagnose, "TRAKT_CLIENT_SECRET", None)
        monkeypatch.setattr(diagnose, "CONFIG_FILE", tmp_path / "missing.json")
        monkeypatch.setattr(diagnose, "CACHE_DIR", tmp_path / "no-cache")
        monkeypatch.setattr(diagnose, "LOG_FILE", tmp_path / "no-log")
        monkeypatch.setattr(diagnose, "load_config", lambda: {})

        diagnose_cmd._check_configuration()

        result = next(r for r in diagnose_cmd.results if r.name == "Trakt Credentials")
        assert result.status == "fail"


# ---------------------------------------------------------------------------
# Issue #62: diagnose must use the credentials the product saved
# ---------------------------------------------------------------------------


class TestDiagnoseUsesSavedPlexCredentials:
    """The interactive first run saves plex_url/plex_token to the config file."""

    @pytest.fixture
    def diagnose_cmd(self):
        return diagnose.DiagnoseCommand()

    @pytest.fixture
    def saved_config(self, monkeypatch, tmp_path):
        import json

        import traktor.config as config_module

        config_file = tmp_path / ".traktor_config.json"
        config_file.write_text(
            json.dumps({"plex_url": "http://plex.local:32400", "plex_token": "fixture-token"}),
            encoding="utf-8",
        )
        monkeypatch.delenv("PLEX_URL", raising=False)
        monkeypatch.delenv("PLEX_TOKEN", raising=False)
        monkeypatch.setattr(config_module, "CONFIG_FILE", config_file)
        return config_file

    def test_configuration_check_passes_on_saved_credentials(self, diagnose_cmd, saved_config):
        diagnose_cmd._check_configuration()

        plex_credentials = [r for r in diagnose_cmd.results if r.name == "Plex Credentials"]
        assert len(plex_credentials) == 1
        assert plex_credentials[0].status == "pass"
        assert "plex.local" in plex_credentials[0].message

    @patch("traktor.diagnose.requests.get")
    def test_connectivity_check_requests_the_saved_plex_url(
        self, mock_get, diagnose_cmd, saved_config, monkeypatch
    ):
        mock_response = Mock()
        mock_response.status_code = 200
        mock_get.return_value = mock_response
        # The permission check opens its own PlexAPI session; this test is about
        # which URL the connectivity check asks for.
        monkeypatch.setattr(diagnose_cmd, "_check_plex_user_permissions", lambda url, token: None)

        diagnose_cmd._check_connectivity()

        plex_calls = [call for call in mock_get.call_args_list if "plex.local" in str(call.args[0])]
        assert plex_calls, "diagnose never requested the saved Plex URL"
        connectivity = [r for r in diagnose_cmd.results if r.name == "Plex Server Connectivity"]
        assert connectivity[0].status == "pass"


# ---------------------------------------------------------------------------
# Issue #116: diagnose reported a corrupt config file as healthy
# ---------------------------------------------------------------------------


def test_the_config_check_fails_for_invalid_json(tmp_path, monkeypatch):
    from traktor import diagnose as diagnose_module

    config_file = tmp_path / ".traktor_config.json"
    config_file.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(diagnose_module, "CONFIG_FILE", config_file)

    assert diagnose_module._config_file_is_readable() is False


def test_the_config_check_passes_for_a_readable_object(tmp_path, monkeypatch):
    from traktor import diagnose as diagnose_module

    config_file = tmp_path / ".traktor_config.json"
    config_file.write_text('{"managed_playlists": []}', encoding="utf-8")
    monkeypatch.setattr(diagnose_module, "CONFIG_FILE", config_file)

    assert diagnose_module._config_file_is_readable() is True


def test_a_config_whose_keys_hold_the_wrong_type_is_not_readable(tmp_path, monkeypatch):
    """load_config discards it, so a green diagnose hides it (issue #140)."""
    from traktor import diagnose as diagnose_module

    config_file = tmp_path / ".traktor_config.json"
    config_file.write_text('{"managed_playlists": {"Victim": {"x": 1}}}', encoding="utf-8")
    monkeypatch.setattr(diagnose_module, "CONFIG_FILE", config_file)

    assert diagnose_module._config_file_is_readable() is False


def test_a_partial_saved_pair_does_not_pass_the_non_interactive_check(tmp_path, monkeypatch):
    """Only plex_url in the config used to read as ready for a scheduler (#142)."""
    from traktor import config as config_module
    from traktor import diagnose as diagnose_module

    config_file = tmp_path / ".traktor_config.json"
    config_file.write_text('{"plex_url": "http://plex.local:32400"}', encoding="utf-8")
    monkeypatch.setattr(config_module, "CONFIG_FILE", config_file)
    monkeypatch.setattr(diagnose_module, "CONFIG_FILE", config_file)
    for name in ("PLEX_URL", "PLEX_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(diagnose_module.sys.stdin, "isatty", lambda: False)

    command = diagnose_module.DiagnoseCommand()
    command._check_common_issues()

    result = next(item for item in command.results if item.name == "Non-Interactive Mode")
    assert result.status == "warn"
