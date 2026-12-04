"""Tests for utils module."""

import json
from unittest.mock import patch

import pytest

import traktor.utils as utils
from traktor.utils import (
    normalize_tmdb_id,
    parse_timestamp,
    restrict_to_owner,
    sanitize_terminal_text,
    write_bytes_atomic,
    write_json_atomic,
    write_text_atomic,
)


class TestNormalizeTmdbId:
    """Tests for normalize_tmdb_id function."""

    def test_normalize_tmdb_id_with_int(self):
        """Test that integer TMDb IDs are converted to strings."""
        result = normalize_tmdb_id(12345)
        assert result == "12345"
        assert isinstance(result, str)

    def test_normalize_tmdb_id_with_string(self):
        """Test that string TMDb IDs are preserved."""
        result = normalize_tmdb_id("67890")
        assert result == "67890"
        assert isinstance(result, str)

    def test_normalize_tmdb_id_with_none(self):
        """Test that None returns None."""
        result = normalize_tmdb_id(None)
        assert result is None

    def test_normalize_tmdb_id_with_zero(self):
        """Test that zero returns None (falsy check)."""
        result = normalize_tmdb_id(0)
        assert result is None

    def test_normalize_tmdb_id_with_empty_string(self):
        """Test that empty string returns None (falsy check)."""
        result = normalize_tmdb_id("")
        assert result is None

    def test_normalize_tmdb_id_with_negative_int(self):
        """Test that negative integers are converted to strings."""
        result = normalize_tmdb_id(-1)
        assert result == "-1"

    def test_normalize_tmdb_id_with_large_int(self):
        """Test that large integers are handled correctly."""
        result = normalize_tmdb_id(999999999)
        assert result == "999999999"

    def test_normalize_tmdb_id_with_whitespace_string(self):
        """Test that whitespace in strings is preserved (not stripped)."""
        result = normalize_tmdb_id(" 123 ")
        assert result == " 123 "

    def test_normalize_tmdb_id_consistency(self):
        """Test that the same input always produces the same output."""
        assert normalize_tmdb_id(123) == normalize_tmdb_id("123")
        assert normalize_tmdb_id(123) == "123"

    def test_normalize_tmdb_id_with_float(self):
        """Test that float values are converted to strings."""
        result = normalize_tmdb_id(123.45)
        assert result == "123.45"

    def test_normalize_tmdb_id_with_boolean_true(self):
        """Test that True is converted to string 'True'."""
        result = normalize_tmdb_id(True)
        assert result == "True"

    def test_normalize_tmdb_id_with_boolean_false(self):
        """Test that False returns None (falsy check)."""
        result = normalize_tmdb_id(False)
        assert result is None


class TestParseTimestamp:
    """Tests for the canonical parse_timestamp function."""

    def test_none_returns_none(self):
        assert parse_timestamp(None) is None

    def test_aware_datetime_converted_to_utc(self):
        from datetime import datetime, timedelta, timezone

        est = timezone(timedelta(hours=-5))
        dt = datetime(2024, 6, 15, 12, 0, 0, tzinfo=est)
        result = parse_timestamp(dt)
        assert result.tzinfo == timezone.utc
        assert result.hour == 17

    def test_naive_datetime_interpreted_as_local(self):
        from datetime import datetime, timezone

        dt = datetime(2024, 6, 15, 12, 0, 0)
        result = parse_timestamp(dt)
        assert result.tzinfo == timezone.utc
        assert result == dt.astimezone(timezone.utc)

    def test_epoch_int(self):
        from datetime import datetime, timezone

        result = parse_timestamp(0)
        assert result == datetime(1970, 1, 1, tzinfo=timezone.utc)

    def test_epoch_float(self):
        from datetime import datetime, timezone

        result = parse_timestamp(1718467200.0)
        assert result == datetime(2024, 6, 15, 16, 0, 0, tzinfo=timezone.utc)

    def test_iso_string_with_z(self):
        from datetime import datetime, timezone

        result = parse_timestamp("2024-06-15T12:00:00Z")
        assert result == datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    def test_naive_iso_string_as_local(self):
        from datetime import datetime, timezone

        result = parse_timestamp("2024-06-15T12:00:00")
        assert result == datetime(2024, 6, 15, 12, 0, 0).astimezone(timezone.utc)

    def test_numeric_string_epoch(self):
        from datetime import datetime, timezone

        result = parse_timestamp("1718467200")
        assert result == datetime(2024, 6, 15, 16, 0, 0, tzinfo=timezone.utc)

    def test_unparseable_string_returns_none(self):
        assert parse_timestamp("not-a-timestamp") is None

    def test_invalid_type_returns_none(self):
        assert parse_timestamp({"dict": True}) is None

    def test_tz_name_interprets_naive(self):
        from datetime import datetime, timezone

        # 12:00 America/New_York (EDT, UTC-4 in June) -> 16:00 UTC
        result = parse_timestamp(datetime(2024, 6, 15, 12, 0, 0), tz_name="America/New_York")
        assert result.tzinfo == timezone.utc
        assert result.hour == 16

    def test_invalid_tz_name_falls_back_to_local(self):
        from datetime import datetime, timezone

        dt = datetime(2024, 6, 15, 12, 0, 0)
        result = parse_timestamp(dt, tz_name="Invalid/Zone")
        assert result.tzinfo == timezone.utc
        assert result == dt.astimezone(timezone.utc)


class TestRestrictToOwnerPermissions:
    """A credential file must end up readable by its owner only (issue #12)."""

    def test_restrict_to_owner_sets_owner_only_permissions(self, tmp_path):
        target = tmp_path / "secret.json"
        target.write_text("data")
        target.chmod(0o644)

        assert restrict_to_owner(target) is True
        assert (target.stat().st_mode & 0o777) == 0o600

    def test_restrict_to_owner_reports_a_refusal(self, tmp_path, monkeypatch):
        target = tmp_path / "secret.json"
        target.write_text("data")

        def deny_chmod(path, mode):
            raise OSError("not permitted")

        monkeypatch.setattr(utils.os, "chmod", deny_chmod)
        assert restrict_to_owner(target) is False


class TestAtomicWrites:
    """A save must never destroy what it was replacing (issue #23)."""

    def test_write_bytes_atomic_replaces_the_file(self, tmp_path):
        target = tmp_path / "state.json"
        target.write_text("old", encoding="utf-8")

        assert write_bytes_atomic(target, b"new") is True
        assert target.read_bytes() == b"new"

    def test_failed_write_keeps_the_previous_content(self, tmp_path):
        target = tmp_path / "state.json"
        target.write_text("good content", encoding="utf-8")

        with patch.object(utils.os, "fsync", side_effect=OSError(28, "No space left on device")):
            assert write_bytes_atomic(target, b"half-written") is False

        assert target.read_text(encoding="utf-8") == "good content"
        assert list(tmp_path.glob(".state.json.*.tmp")) == []

    def test_write_json_atomic_round_trips(self, tmp_path):
        target = tmp_path / "nested" / "config.json"

        assert write_json_atomic(target, {"a": [1, 2]}) is True
        assert json.loads(target.read_text(encoding="utf-8")) == {"a": [1, 2]}

    def test_write_text_atomic_keeps_requested_mode(self, tmp_path):
        target = tmp_path / ".env"

        assert write_text_atomic(target, "TOKEN=1\n", mode=0o600) is True
        assert (target.stat().st_mode & 0o777) == 0o600


class TestSanitizeTerminalText:
    """Remote text is displayed, never obeyed (issue #43)."""

    @pytest.mark.parametrize(
        "payload",
        [
            "\x1b]52;c;Y2xpcGJvYXJkLXN0ZWFs\x07",
            "line\rforged",
            "\x9b2Jcleared",
        ],
    )
    def test_control_bytes_are_escaped(self, payload):
        rendered = sanitize_terminal_text(payload)

        assert "\\x" in rendered
        assert not any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in rendered)

    def test_plain_text_and_newlines_survive(self):
        assert sanitize_terminal_text("notes\nsecond line") == "notes\nsecond line"

    def test_none_renders_as_empty(self):
        assert sanitize_terminal_text(None) == ""


# ---------------------------------------------------------------------------
# Issue #63: one converter owns the ru_maxrss platform split
# ---------------------------------------------------------------------------


class TestRusageMaxrssToMb:
    """`ru_maxrss` is kilobytes on Linux and bytes on macOS."""

    def test_darwin_bytes_are_divided_by_a_megabyte(self, monkeypatch):
        import traktor.utils as utils_module

        monkeypatch.setattr(utils_module.sys, "platform", "darwin")
        assert utils_module.rusage_maxrss_to_mb(314572800) == 300.0

    def test_linux_kilobytes_are_divided_by_1024(self, monkeypatch):
        import traktor.utils as utils_module

        monkeypatch.setattr(utils_module.sys, "platform", "linux")
        assert utils_module.rusage_maxrss_to_mb(307200) == 300.0


# ---------------------------------------------------------------------------
# Issue #81: a gzip payload is untrusted input and must not expand unbounded
# ---------------------------------------------------------------------------


class TestBoundedGzipReads:
    """A small gzip file can expand past what the host has."""

    def test_a_normal_payload_reads_back_whole(self, tmp_path):
        import gzip

        path = tmp_path / "cache.json.gz"
        with gzip.open(path, "wb") as f:
            f.write(b'{"movies": []}')

        assert utils.read_gzip_text(path) == '{"movies": []}'
        assert utils.read_gzip_bytes(path) == b'{"movies": []}'

    def test_a_payload_past_the_size_limit_is_refused(self, tmp_path):
        import gzip

        path = tmp_path / "bomb.json.gz"
        with gzip.open(path, "wb", compresslevel=9) as f:
            f.write(b"0" * (256 * 1024))

        with pytest.raises(utils.DecompressionLimitError):
            utils.read_gzip_text(path, max_bytes=4096)

    def test_a_payload_past_the_ratio_limit_is_refused(self, tmp_path, monkeypatch):
        import gzip

        monkeypatch.setattr(utils, "RATIO_GUARDED_MIN_BYTES", 4096)
        monkeypatch.setattr(utils, "MAX_DECOMPRESSION_RATIO", 20)
        path = tmp_path / "bomb.json.gz"
        with gzip.open(path, "wb", compresslevel=9) as f:
            f.write(b"0" * (1024 * 1024))

        with pytest.raises(utils.DecompressionLimitError, match="expands"):
            utils.read_gzip_text(path)

    def test_a_large_but_ordinary_payload_is_not_refused(self, tmp_path):
        import gzip

        path = tmp_path / "cache.json.gz"
        # Repeated JSON keys compress far past 20x, so a ratio-only rule would
        # refuse a legitimate cache: the size ceiling is what decides.
        raw = b'{"title": "A Movie", "year": 2024}\n' * 20000
        with gzip.open(path, "wb", compresslevel=9) as f:
            f.write(raw)

        assert utils.read_gzip_bytes(path) == raw


def test_file_lock_refuses_a_symlinked_lock_path(tmp_path):
    """A planted symlink made traktor create a file elsewhere (#158)."""
    import os

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "created-through-lock"
    os.symlink(victim, state_dir / "state.json.lock")

    with utils.file_lock(state_dir / "state.json", timeout=0.1):
        (state_dir / "state.json").write_text("{}", encoding="utf-8")

    assert not victim.exists()
