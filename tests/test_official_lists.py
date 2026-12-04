"""Tests for official lists service."""

import json
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from traktor.official_lists import OfficialListsService


class TestOfficialListsService:
    """Tests for OfficialListsService."""

    @pytest.fixture
    def service(self, tmp_path):
        """Create an OfficialListsService with temporary cache directory."""
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_client_id"):
            service = OfficialListsService(cache_dir=tmp_path)
            return service

    @pytest.fixture
    def sample_movie_items(self):
        """Sample movie items for testing."""
        return [
            {
                "type": "movie",
                "movie": {
                    "title": "Movie 1",
                    "year": 2024,
                    "ids": {"imdb": "tt1111111", "tmdb": 11111},
                },
                "score": 10,
                "watchers": 100,
            },
            {
                "type": "movie",
                "movie": {
                    "title": "Movie 2",
                    "year": 2024,
                    "ids": {"imdb": "tt2222222", "tmdb": 22222},
                },
                "score": 8,
                "watchers": 50,
            },
        ]

    @pytest.fixture
    def sample_show_items(self):
        """Sample show items for testing."""
        return [
            {
                "type": "show",
                "show": {
                    "title": "Show 1",
                    "year": 2024,
                    "ids": {"imdb": "tt3333333", "tmdb": 33333},
                },
                "score": 10,
                "watchers": 75,
            },
            {
                "type": "show",
                "show": {
                    "title": "Show 2",
                    "year": 2024,
                    "ids": {"imdb": "tt4444444", "tmdb": 44444},
                },
                "score": 6,
                "watchers": 25,
            },
        ]

    def test_init(self, tmp_path):
        """Test service initialization."""
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)
            assert service.cache_dir == tmp_path
            assert service.client is not None

    def test_init_creates_cache_dir(self, tmp_path):
        """Test that initialization creates cache directory."""
        cache_dir = tmp_path / "nested" / "cache"
        assert not cache_dir.exists()

        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            _ = OfficialListsService(cache_dir=cache_dir)
            assert cache_dir.exists()

    def test_get_cache_file(self, service):
        """Test cache file path generation."""
        path = service._get_cache_file("movies.trending")
        assert path.name == "movies_trending.json"
        assert path.parent == service.cache_dir

    def test_is_cache_valid_no_file(self, service):
        """Test cache validation when file doesn't exist."""
        assert service._is_cache_valid("movies.trending") is False

    def test_is_cache_valid_fresh(self, service, sample_movie_items):
        """Test cache validation with fresh cache."""
        # Save fresh cache
        service._save_cache("movies.trending", sample_movie_items)
        assert service._is_cache_valid("movies.trending") is True

    def test_is_cache_valid_expired(self, service, sample_movie_items):
        """Test cache validation with expired cache."""
        # Save cache
        service._save_cache("movies.trending", sample_movie_items)

        # Modify file modification time to be in the past
        cache_file = service._get_cache_file("movies.trending")
        old_time = time.time() - 7200  # 2 hours ago
        import os

        os.utime(cache_file, (old_time, old_time))

        # Cache should be expired (trending TTL is 1 hour)
        assert service._is_cache_valid("movies.trending") is False

    def test_load_cache_valid(self, service, sample_movie_items):
        """Test loading valid cache."""
        service._save_cache("movies.trending", sample_movie_items)
        loaded = service._load_cache("movies.trending")
        assert loaded is not None
        assert len(loaded) == 2

    def test_load_cache_invalid(self, service):
        """Test loading invalid cache returns None."""
        loaded = service._load_cache("movies.trending")
        assert loaded is None

    def test_save_cache(self, service, sample_movie_items):
        """Test saving cache."""
        service._save_cache("movies.trending", sample_movie_items)

        cache_file = service._get_cache_file("movies.trending")
        assert cache_file.exists()

        with open(cache_file, "r") as f:
            data = json.load(f)
        assert len(data) == 2
        assert data[0]["movie"]["title"] == "Movie 1"

    def test_deduplicate_items(self, service, sample_movie_items, sample_show_items):
        """Test item deduplication."""
        # Add duplicate movie with different score
        duplicate_movie = {
            "type": "movie",
            "movie": {
                "title": "Movie 1",
                "year": 2024,
                "ids": {"imdb": "tt1111111", "tmdb": 11111},
            },
            "score": 6,
            "watchers": 30,
        }

        all_items = [
            ("endpoint1", sample_movie_items[0]),  # Movie 1, score 10
            ("endpoint2", duplicate_movie),  # Movie 1, score 6 (duplicate)
            ("endpoint1", sample_movie_items[1]),  # Movie 2, score 8
            ("endpoint1", sample_show_items[0]),  # Show 1
            ("endpoint2", sample_show_items[1]),  # Show 2
        ]

        result = service._deduplicate_items(all_items)

        assert len(result["movies"]) == 2
        assert len(result["shows"]) == 2

        # Movie 1 should have combined score of 16 (10 + 6)
        movie1 = next(m for m in result["movies"] if m["movie"]["title"] == "Movie 1")
        assert movie1["combined_score"] == 16
        assert "endpoint1" in movie1["sources"]
        assert "endpoint2" in movie1["sources"]

        # Movies should be sorted by score (highest first)
        assert result["movies"][0]["combined_score"] >= result["movies"][1]["combined_score"]

    def test_deduplicate_items_no_ids(self, service):
        """Test deduplication of items without IDs."""
        items_without_ids = [
            (
                "endpoint1",
                {
                    "type": "movie",
                    "movie": {"title": "No ID Movie", "year": 2024, "ids": {}},
                    "score": 10,
                },
            )
        ]

        result = service._deduplicate_items(items_without_ids)
        assert len(result["movies"]) == 0  # Should skip items without IDs

    def test_deduplicate_items_empty_input(self, service):
        """Test deduplication with empty input."""
        result = service._deduplicate_items([])
        assert len(result["movies"]) == 0
        assert len(result["shows"]) == 0

    def test_deduplicate_items_single_item(self, service, sample_movie_items):
        """Test deduplication with a single item."""
        all_items = [("endpoint1", sample_movie_items[0])]
        result = service._deduplicate_items(all_items)
        assert len(result["movies"]) == 1
        assert len(result["shows"]) == 0
        assert result["movies"][0]["combined_score"] == 10

    @patch("traktor.official_lists.TraktOfficialClient.get_endpoint")
    def test_fetch_endpoint_success(self, mock_get_endpoint, service, sample_movie_items):
        """Test fetching endpoint with success."""
        mock_get_endpoint.return_value = sample_movie_items

        result = service.fetch_endpoint("movies.trending", use_cache=False)
        assert len(result) == 2
        mock_get_endpoint.assert_called_once()

    @patch("traktor.official_lists.TraktOfficialClient.get_endpoint")
    def test_fetch_endpoint_uses_cache(self, mock_get_endpoint, service, sample_movie_items):
        """Test that fetch uses cache when available."""
        # Pre-populate cache
        service._save_cache("movies.trending", sample_movie_items)

        result = service.fetch_endpoint("movies.trending", use_cache=True)
        assert len(result) == 2
        mock_get_endpoint.assert_not_called()  # Should not call API

    @patch("traktor.official_lists.TraktOfficialClient.get_endpoint")
    def test_fetch_endpoint_fallback_to_stale_cache(
        self, mock_get_endpoint, service, sample_movie_items
    ):
        """Test fallback to stale cache on API failure."""
        # Pre-populate cache
        service._save_cache("movies.trending", sample_movie_items)

        # Make cache expired
        cache_file = service._get_cache_file("movies.trending")
        old_time = time.time() - 7200
        import os

        os.utime(cache_file, (old_time, old_time))

        # API fails
        mock_get_endpoint.side_effect = Exception("API error")

        result = service.fetch_endpoint("movies.trending", use_cache=True)
        assert len(result) == 2  # Should use stale cache

    @patch("traktor.official_lists.TraktOfficialClient.get_endpoint")
    def test_fetch_multiple_endpoints(self, mock_get_endpoint, service, sample_movie_items):
        """Test fetching multiple endpoints."""
        mock_get_endpoint.return_value = sample_movie_items

        endpoints = ["movies.trending", "movies.popular"]
        result = service.fetch_multiple_endpoints(endpoints, use_cache=False)

        assert len(result) == 2
        assert "movies.trending" in result
        assert "movies.popular" in result
        assert mock_get_endpoint.call_count == 2

    def test_aggregate_items(self, service, sample_movie_items, sample_show_items):
        """Test aggregating items from multiple endpoints."""
        endpoint_results = {
            "movies.trending": sample_movie_items,
            "shows.trending": sample_show_items,
        }

        result = service.aggregate_items(endpoint_results)
        assert len(result["movies"]) == 2
        assert len(result["shows"]) == 2

    def test_get_playlists_from_endpoints_separate(self, service, sample_movie_items):
        """Test getting separate playlists per endpoint."""
        with patch.object(service, "fetch_endpoint") as mock_fetch:
            mock_fetch.return_value = sample_movie_items

            playlists = service.get_playlists_from_endpoints(
                ["movies.trending"], separate_playlists=True
            )

            assert len(playlists) == 1
            assert playlists[0]["name"] == "Trakt Movies - Trending"
            assert "Updated automatically" in playlists[0]["description"]
            assert playlists[0]["source"] == "movies.trending"

    def test_get_playlists_from_endpoints_stats_with_period(self, service, sample_movie_items):
        """Test getting playlists for stats endpoints with period."""
        with patch.object(service, "fetch_endpoint") as mock_fetch:
            mock_fetch.return_value = sample_movie_items

            playlists = service.get_playlists_from_endpoints(
                ["movies.played"], period="monthly", separate_playlists=True
            )

            assert len(playlists) == 1
            assert "Monthly" in playlists[0]["name"]
            assert "monthly" in playlists[0]["description"]

    def test_get_playlists_from_endpoints_merged(
        self, service, sample_movie_items, sample_show_items
    ):
        """Test getting merged playlists by type."""
        with patch.object(service, "fetch_multiple_endpoints") as mock_fetch:
            mock_fetch.return_value = {
                "movies.trending": sample_movie_items,
                "shows.trending": sample_show_items,
            }

            playlists = service.get_playlists_from_endpoints(
                ["movies.trending", "shows.trending"], separate_playlists=False
            )

            # Should create two playlists: one for movies, one for shows
            assert len(playlists) == 2
            movie_playlist = next(p for p in playlists if "Movies" in p["name"])
            show_playlist = next(p for p in playlists if "Shows" in p["name"])
            assert "aggregated" in movie_playlist["source"]
            assert "aggregated" in show_playlist["source"]

    def test_clear_cache_specific(self, service, sample_movie_items):
        """Test clearing cache for specific endpoint."""
        service._save_cache("movies.trending", sample_movie_items)
        cache_file = service._get_cache_file("movies.trending")
        assert cache_file.exists()

        service.clear_cache("movies.trending")
        assert not cache_file.exists()

    def test_clear_cache_all(self, service, sample_movie_items):
        """Test clearing all cache."""
        service._save_cache("movies.trending", sample_movie_items)
        service._save_cache("movies.popular", sample_movie_items)

        service.clear_cache()

        assert len(list(service.cache_dir.glob("*.json"))) == 0

    def test_get_default_endpoints(self):
        """Test getting default endpoints."""
        defaults = OfficialListsService.get_default_endpoints()
        assert "movies.trending" in defaults
        assert "movies.popular" in defaults
        assert "shows.trending" in defaults
        assert "shows.popular" in defaults

    def test_parse_endpoint_list_valid(self):
        """Test parsing valid endpoint list."""
        endpoints = OfficialListsService.parse_endpoint_list(
            "movies.trending,shows.popular,movies.anticipated"
        )
        assert len(endpoints) == 3
        assert "movies.trending" in endpoints
        assert "shows.popular" in endpoints

    def test_parse_endpoint_list_invalid(self):
        """Test parsing endpoint list with invalid entries."""
        endpoints = OfficialListsService.parse_endpoint_list(
            "movies.trending,invalid.endpoint,shows.popular"
        )
        assert len(endpoints) == 2
        assert "invalid.endpoint" not in endpoints

    def test_parse_endpoint_list_empty(self):
        """Test parsing empty endpoint list."""
        endpoints = OfficialListsService.parse_endpoint_list("")
        assert len(endpoints) == 0


class TestOfficialListsServiceIntegration:
    """Integration tests for OfficialListsService."""

    def test_full_workflow(self, tmp_path):
        """Test full workflow from fetch to playlist generation."""
        movie_items = [
            {
                "type": "movie",
                "movie": {
                    "title": "Test Movie",
                    "year": 2024,
                    "ids": {"imdb": "tt1234567", "tmdb": 12345},
                },
                "score": 10,
                "watchers": 100,
            }
        ]

        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)

            with patch.object(service.client, "get_endpoint", return_value=movie_items):
                # Fetch and create playlists
                playlists = service.get_playlists_from_endpoints(
                    ["movies.trending"], separate_playlists=True
                )

                assert len(playlists) == 1
                assert playlists[0]["name"] == "Trakt Movies - Trending"
                assert len(playlists[0]["items"]) == 1

                # Verify cache was created
                cache_file = service._get_cache_file("movies.trending")
                assert cache_file.exists()


class TestOfficialListsServiceMultiplePeriods:
    """Tests for multiple periods support in official lists."""

    def test_get_playlists_from_multiple_periods(self, tmp_path):
        """Test generating playlists for multiple periods."""
        movie_items_weekly = [
            {
                "type": "movie",
                "movie": {
                    "title": "Weekly Movie",
                    "year": 2024,
                    "ids": {"imdb": "tt1111111", "tmdb": 11111},
                },
                "score": 10,
                "watchers": 100,
            }
        ]
        movie_items_monthly = [
            {
                "type": "movie",
                "movie": {
                    "title": "Monthly Movie",
                    "year": 2024,
                    "ids": {"imdb": "tt2222222", "tmdb": 22222},
                },
                "score": 8,
                "watchers": 50,
            }
        ]

        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)

            # Mock fetch_endpoint to return different items for different periods
            def mock_fetch(endpoint, period, use_cache=True):
                if period == "weekly":
                    return movie_items_weekly
                elif period == "monthly":
                    return movie_items_monthly
                return []

            with patch.object(service, "fetch_endpoint", side_effect=mock_fetch):
                # Fetch weekly playlists
                weekly_playlists = service.get_playlists_from_endpoints(
                    ["movies.played"], period="weekly", separate_playlists=True
                )

                # Fetch monthly playlists
                monthly_playlists = service.get_playlists_from_endpoints(
                    ["movies.played"], period="monthly", separate_playlists=True
                )

                # Combine (simulating what sync.py does)
                all_playlists = weekly_playlists + monthly_playlists

                assert len(all_playlists) == 2

                # Check weekly playlist
                weekly = next(p for p in all_playlists if "Weekly" in p["name"])
                assert weekly["name"] == "Trakt Movies - Played (Weekly)"
                assert len(weekly["items"]) == 1
                assert weekly["items"][0]["movie"]["title"] == "Weekly Movie"

                # Check monthly playlist
                monthly = next(p for p in all_playlists if "Monthly" in p["name"])
                assert monthly["name"] == "Trakt Movies - Played (Monthly)"
                assert len(monthly["items"]) == 1
                assert monthly["items"][0]["movie"]["title"] == "Monthly Movie"


class TestOfficialListsServiceEdgeCases:
    """Edge case tests for OfficialListsService."""

    def test_deduplicate_items_with_show_only(self, tmp_path):
        """Test deduplication when only show items exist."""
        show_items = [
            (
                "endpoint1",
                {
                    "type": "show",
                    "show": {
                        "title": "Show 1",
                        "year": 2024,
                        "ids": {"imdb": "tt1111111", "tmdb": 11111},
                    },
                    "score": 10,
                    "watchers": 100,
                },
            )
        ]
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)
            result = service._deduplicate_items(show_items)
            assert len(result["movies"]) == 0
            assert len(result["shows"]) == 1

    def test_fetch_endpoint_stale_cache_fallback_with_request_exception(self, tmp_path):
        """Test stale cache fallback when RequestException occurs."""
        import requests

        movie_items = [
            {
                "type": "movie",
                "movie": {
                    "title": "Test Movie",
                    "year": 2024,
                    "ids": {"imdb": "tt1234567", "tmdb": 12345},
                },
                "score": 10,
                "watchers": 100,
            }
        ]

        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)

            # Pre-populate cache
            service._save_cache("movies.trending", movie_items)

            # Make cache expired
            cache_file = service._get_cache_file("movies.trending")
            old_time = time.time() - 7200
            import os as os_mod

            os_mod.utime(cache_file, (old_time, old_time))

            # API fails with RequestException
            with patch.object(
                service.client,
                "get_endpoint",
                side_effect=requests.exceptions.RequestException("Network error"),
            ):
                result = service.fetch_endpoint("movies.trending", use_cache=True)
                assert len(result) == 1  # Should use stale cache

    def test_fetch_endpoint_no_cache_no_fallback(self, tmp_path):
        """Test that fetch returns empty when no cache and API fails."""
        import requests

        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)

            with patch.object(
                service.client,
                "get_endpoint",
                side_effect=requests.exceptions.RequestException("Network error"),
            ):
                result = service.fetch_endpoint("movies.trending", use_cache=True)
                assert result == []

    def test_parse_endpoint_list_with_whitespace(self):
        """Test endpoint parsing handles whitespace."""
        endpoints = OfficialListsService.parse_endpoint_list(
            "movies.trending, shows.popular , movies.anticipated"
        )
        assert len(endpoints) == 3
        assert "movies.trending" in endpoints
        assert "shows.popular" in endpoints
        assert "movies.anticipated" in endpoints

    def test_parse_endpoint_list_with_all_valid(self):
        """Test parsing with all valid endpoints."""
        all_endpoints = ",".join(OfficialListsService.get_default_endpoints())
        endpoints = OfficialListsService.parse_endpoint_list(all_endpoints)
        assert len(endpoints) > 0
        for ep in endpoints:
            assert ep in OfficialListsService.get_default_endpoints()

    def test_get_playlists_empty_endpoints(self, tmp_path):
        """Test getting playlists with empty endpoint list."""
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            service = OfficialListsService(cache_dir=tmp_path)
            playlists = service.get_playlists_from_endpoints([], separate_playlists=True)
            assert len(playlists) == 0


# ---------------------------------------------------------------------------
# Issue #66: the cache is keyed by period, not just by endpoint
# ---------------------------------------------------------------------------


class TestPeriodAwareCache:
    """A monthly request must not be served the weekly answer."""

    @pytest.fixture
    def service(self, tmp_path):
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_client_id"):
            return OfficialListsService(cache_dir=tmp_path)

    def _items(self, period):
        return [
            {
                "type": "movie",
                "movie": {"title": f"{period} movie", "year": 2024, "ids": {"imdb": "tt1"}},
                "score": 1,
            }
        ]

    def test_each_period_is_fetched_once_and_cached_under_its_own_name(self, service):
        """Weekly and monthly both reach the API and land in two files (#66)."""
        calls = []

        def fake_get_endpoint(endpoint_name, period="weekly"):
            calls.append((endpoint_name, period))
            return self._items(period)

        service.client.get_endpoint = fake_get_endpoint

        weekly = service.fetch_endpoint("movies.played", period="weekly")
        monthly = service.fetch_endpoint("movies.played", period="monthly")

        assert [period for _, period in calls] == ["weekly", "monthly"]
        assert weekly[0]["movie"]["title"] == "weekly movie"
        assert monthly[0]["movie"]["title"] == "monthly movie"
        assert (service.cache_dir / "movies_played_weekly.json").exists()
        assert (service.cache_dir / "movies_played_monthly.json").exists()

    def test_a_cached_period_is_served_from_its_own_file(self, service):
        """The second weekly call is a cache hit, not a third API call."""
        calls = []

        def fake_get_endpoint(endpoint_name, period="weekly"):
            calls.append(period)
            return self._items(period)

        service.client.get_endpoint = fake_get_endpoint

        service.fetch_endpoint("movies.played", period="weekly")
        service.fetch_endpoint("movies.played", period="monthly")
        again = service.fetch_endpoint("movies.played", period="weekly")

        assert calls == ["weekly", "monthly"]
        assert again[0]["movie"]["title"] == "weekly movie"

    def test_endpoints_without_a_period_keep_their_plain_cache_name(self, service):
        """Trending does not depend on the period, so its cache name is unchanged."""
        service.client.get_endpoint = lambda endpoint_name, period="weekly": self._items(period)

        service.fetch_endpoint("movies.trending", period="weekly")

        assert service._get_cache_file("movies.trending").name == "movies_trending.json"
        assert (service.cache_dir / "movies_trending.json").exists()

    def test_clearing_one_period_leaves_the_other(self, service):
        """Asking to clear monthly must not delete the weekly cache file."""
        service.client.get_endpoint = lambda endpoint_name, period="weekly": self._items(period)
        service.fetch_endpoint("movies.played", period="weekly")
        service.fetch_endpoint("movies.played", period="monthly")

        service.clear_cache("movies.played", period="monthly")

        assert not (service.cache_dir / "movies_played_monthly.json").exists()
        assert (service.cache_dir / "movies_played_weekly.json").exists()


# ---------------------------------------------------------------------------
# Issue #97: an unvalidated period escaped the cache directory
# ---------------------------------------------------------------------------


def test_a_traversal_period_cannot_escape_the_cache_directory(tmp_path):
    """A period is a name, not a path: anything else falls back to weekly (#97)."""
    with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_client_id"):
        service = OfficialListsService(cache_dir=tmp_path / "cache")

    cache_file = service._get_cache_file("movies.played", period="../../../outside")

    assert cache_file.parent == service.cache_dir
    assert cache_file.name == "movies_played_weekly.json"


def test_clearing_a_traversal_period_cannot_delete_outside_the_cache(tmp_path):
    """clear_cache unlinks the same confined path, so a victim file survives."""
    with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_client_id"):
        service = OfficialListsService(cache_dir=tmp_path / "cache" / "official")
        victim = tmp_path / "cache" / "victim.json"
        victim.write_text("{}", encoding="utf-8")

        service.clear_cache("movies.played", period="../../../victim")

    assert victim.exists()


# ---------------------------------------------------------------------------
# Issue #82: a merged playlist must not lose an earlier period's items
# ---------------------------------------------------------------------------


class TestMergedPlaylistsAcrossPeriods:
    """Merged mode writes one playlist per media type, and titles key a playlist."""

    PERIOD_ITEMS = {
        "weekly": [
            {
                "type": "movie",
                "movie": {"title": "Weekly Only", "year": 2020, "ids": {"imdb": "tt-weekly"}},
                "score": 6,
                "watchers": 10,
            }
        ],
        "monthly": [
            {
                "type": "movie",
                "movie": {"title": "Monthly Only", "year": 2021, "ids": {"imdb": "tt-monthly"}},
                "score": 6,
                "watchers": 10,
            }
        ],
    }

    @pytest.fixture
    def service(self, tmp_path):
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_id"):
            svc = OfficialListsService(cache_dir=tmp_path)
        svc.client.get_endpoint = lambda name, period="weekly", limit=None: (
            self.PERIOD_ITEMS[period]
        )
        return svc

    def test_a_per_period_call_names_its_period(self, service):
        """A caller looping periods must not have one period overwrite another."""
        store = {}
        for period in ("weekly", "monthly"):
            for playlist in service.get_playlists_from_endpoints(
                ["movies.played"], period=period, use_cache=False, separate_playlists=False
            ):
                store[playlist["name"]] = [
                    item["movie"]["ids"]["imdb"] for item in playlist["items"]
                ]

        assert store == {
            "Trakt Official - Movies (Weekly)": ["tt-weekly"],
            "Trakt Official - Movies (Monthly)": ["tt-monthly"],
        }

    def test_a_caller_that_names_every_period_gets_one_merged_playlist(self, service):
        """One call covering both periods keeps the stable name and every item."""
        playlists = service.get_playlists_from_endpoints(
            ["movies.played"],
            period="weekly",
            use_cache=False,
            separate_playlists=False,
            periods=["weekly", "monthly"],
        )

        assert len(playlists) == 1
        assert playlists[0]["name"] == "Trakt Official - Movies"
        assert {item["movie"]["ids"]["imdb"] for item in playlists[0]["items"]} == {
            "tt-weekly",
            "tt-monthly",
        }

    def test_one_period_keeps_the_plain_title(self, service):
        """The default run is a single period, and its playlist name must not move."""
        playlists = service.get_playlists_from_endpoints(
            ["movies.played"],
            period="weekly",
            use_cache=False,
            separate_playlists=False,
            periods=["weekly"],
        )

        assert [playlist["name"] for playlist in playlists] == ["Trakt Official - Movies"]


class TestFailedEndpointTracking:
    """A failed fetch must be distinguishable from an empty list (issue #105)."""

    def test_fetch_endpoint_records_a_failed_endpoint(self, tmp_path):
        service = OfficialListsService(cache_dir=tmp_path)
        service.client = MagicMock()
        service.client.get_endpoint.side_effect = requests.exceptions.ConnectionError("503")

        assert service.fetch_endpoint("movies.trending", "weekly") == []
        assert service.failed_endpoints == {"movies.trending"}

    def test_a_cached_answer_is_not_a_failure(self, tmp_path):
        service = OfficialListsService(cache_dir=tmp_path)
        service.client = MagicMock()
        service.client.get_endpoint.return_value = [{"type": "movie"}]

        assert service.fetch_endpoint("movies.trending", "weekly") == [{"type": "movie"}]
        assert service.failed_endpoints == set()

    def test_a_raising_endpoint_is_recorded_as_failed(self, tmp_path):
        """An endpoint that raises in the pool is as unavailable as one that gave up (#105)."""
        service = OfficialListsService(cache_dir=tmp_path)

        def explode(*args, **kwargs):
            raise ValueError("bad payload")

        service.fetch_endpoint = explode

        results = service.fetch_multiple_endpoints(["movies.trending"], max_workers=1)

        assert results == {"movies.trending": []}
        assert service.failed_endpoints == {"movies.trending"}


class TestPeriodSpellingIsCanonical:
    """The cache key and the API request must agree on the period (issue #130)."""

    @pytest.fixture
    def service(self, tmp_path):
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_client_id"):
            return OfficialListsService(cache_dir=tmp_path)

    @pytest.mark.parametrize(
        "requested, canonical", [("Monthly", "monthly"), (" monthly ", "monthly")]
    )
    @patch("traktor.official_lists.TraktOfficialClient.get_endpoint")
    def test_a_case_variant_period_is_requested_and_cached_alike(
        self, mock_get_endpoint, requested, canonical, service
    ):
        mock_get_endpoint.return_value = [
            {"type": "movie", "movie": {"title": "monthly item", "ids": {"imdb": "tt1"}}}
        ]

        service.fetch_endpoint("movies.played", requested, use_cache=True)

        mock_get_endpoint.assert_called_once()
        assert mock_get_endpoint.call_args.kwargs["period"] == canonical
        cache_file = service._get_cache_file("movies.played", canonical)
        assert cache_file.exists()
        assert "monthly item" in cache_file.read_text(encoding="utf-8")


class TestCacheFreshnessIsAbsolute:
    """Cache age is measured between instants, not between wall clocks (#131)."""

    @pytest.fixture
    def service(self, tmp_path):
        with patch("traktor.trakt_official.TRAKT_CLIENT_ID", "test_client_id"):
            return OfficialListsService(cache_dir=tmp_path)

    def test_an_elapsed_4500s_over_a_3600s_ttl_is_expired(self, service, monkeypatch):
        import os
        from types import SimpleNamespace

        from traktor import official_lists

        items = [
            {
                "type": "movie",
                "movie": {"title": "Movie 1", "year": 2024, "ids": {"imdb": "tt1111111"}},
                "score": 10,
            }
        ]
        service._save_cache("movies.trending", items)
        cache_file = service._get_cache_file("movies.trending")
        # 2024-11-03 05:30 UTC, which is 01:30 EDT.
        before_fallback = 1730611800
        os.utime(cache_file, (before_fallback, before_fallback))

        # 06:45 UTC is 01:45 EST: 4500 seconds later, past the 1-hour TTL, even
        # though the naive local subtraction counts only 15 minutes.
        monkeypatch.setattr(official_lists, "time", SimpleNamespace(time=lambda: 1730616300))

        assert service._is_cache_valid("movies.trending") is False


def test_cancelling_a_fetch_stops_the_queued_endpoints(tmp_path):
    """The pool waited for the queue, so Ctrl+C fetched everything (#154)."""
    from traktor.official_lists import OfficialListsService

    service = OfficialListsService(cache_dir=tmp_path)
    started = []

    def fetch(endpoint_name, period="weekly", use_cache=True):
        started.append(endpoint_name)
        if len(started) == 1:
            raise KeyboardInterrupt
        return []

    service.fetch_endpoint = fetch

    with pytest.raises(KeyboardInterrupt):
        service.fetch_multiple_endpoints(
            [f"movies.endpoint{index}" for index in range(6)], max_workers=1
        )

    assert started == ["movies.endpoint0"], f"queued endpoints still ran: {started}"
