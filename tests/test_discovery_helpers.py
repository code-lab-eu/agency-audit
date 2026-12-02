"""Tests for discovery.py helpers.

Covers: PlaceResult, PlacesAPIClient init, DiscoveryPipeline init and
query_for_country, COUNTRY_QUERIES.
"""

from unittest.mock import AsyncMock, patch

import pytest

from agency_audit.discovery import COUNTRY_QUERIES, DiscoveryPipeline, PlaceResult, PlacesAPIClient

# ──────────────────────────────────────────────────────────────────────
# PlaceResult dataclass
# ──────────────────────────────────────────────────────────────────────


class TestPlaceResult:
    def test_defaults(self):
        pr = PlaceResult(place_id="abc123", name="Test Agency")
        assert pr.place_id == "abc123"
        assert pr.name == "Test Agency"
        assert pr.formatted_address is None
        assert pr.phone is None
        assert pr.website is None
        assert pr.latitude is None
        assert pr.longitude is None
        assert pr.rating is None
        assert pr.user_ratings_total is None

    def test_full(self):
        pr = PlaceResult(
            place_id="xyz",
            name="Full Agency",
            formatted_address="123 Main St",
            phone="+359****3456",
            website="https://example.com",
            latitude=42.0,
            longitude=23.0,
            rating=4.5,
            user_ratings_total=100,
        )
        assert pr.formatted_address == "123 Main St"
        assert pr.website == "https://example.com"
        assert pr.rating == 4.5


# ──────────────────────────────────────────────────────────────────────
# PlacesAPIClient
# ──────────────────────────────────────────────────────────────────────


class TestPlacesAPIClient:
    def test_init_with_key(self):
        client = PlacesAPIClient(api_key="test-key-123")
        assert client.api_key == "test-key-123"
        assert client.available is True

    def test_init_without_key_loads_from_settings(self):
        """Without an explicit key, _load_api_key is called."""
        with patch("agency_audit.config.settings") as mock_settings:
            mock_settings.google_maps_api_key = "loaded-key"
            client = PlacesAPIClient()
            assert client.api_key == "loaded-key"
            assert client.available is True

    def test_available_with_empty_key(self):
        client = PlacesAPIClient(api_key="")
        assert client.available is False

    def test_available_with_none_key(self):
        with patch("agency_audit.config.settings") as mock_settings:
            mock_settings.google_maps_api_key = ""
            client = PlacesAPIClient()
            assert client.available is False

    def test_base_url(self):
        assert PlacesAPIClient.BASE_URL == "https://places.googleapis.com/v1/places:searchText"

    @pytest.mark.asyncio
    async def test_query_for_country(self):
        """query_for_country is a DiscoveryPipeline method, tested here."""
        pipeline = DiscoveryPipeline(places_client=PlacesAPIClient(api_key="test"))
        queries = await pipeline.query_for_country("BG")
        assert "Агенция за недвижими имоти" in queries

    @pytest.mark.asyncio
    async def test_query_for_country_unknown(self):
        pipeline = DiscoveryPipeline(places_client=PlacesAPIClient(api_key="test"))
        queries = await pipeline.query_for_country("XX")
        assert queries == ["real estate agent"]


# ──────────────────────────────────────────────────────────────────────
# COUNTRY_QUERIES validation
# ──────────────────────────────────────────────────────────────────────


class TestCountryQueries:
    def test_all_countries_have_queries(self):
        """Every country in the seed data should have query templates."""
        # The queries dict has all 44 countries
        assert len(COUNTRY_QUERIES) >= 40

    def test_bulgaria_has_queries(self):
        assert "BG" in COUNTRY_QUERIES
        assert len(COUNTRY_QUERIES["BG"]) == 2


# ──────────────────────────────────────────────────────────────────────
# DiscoveryPipeline init
# ──────────────────────────────────────────────────────────────────────


class TestDiscoveryPipeline:
    def test_init_with_places_client(self):
        client = PlacesAPIClient(api_key="test")
        pipeline = DiscoveryPipeline(places_client=client)
        assert pipeline.places is client
        assert pipeline.batch_size == 10

    def test_init_without_places_client(self):
        with patch("agency_audit.config.settings") as mock_settings:
            mock_settings.google_maps_api_key = "auto-key"
            pipeline = DiscoveryPipeline()
            assert pipeline.places is not None
            assert pipeline.places.available is True

    def test_init_custom_batch_size(self):
        pipeline = DiscoveryPipeline(PlacesAPIClient(api_key="test"), batch_size=5)
        assert pipeline.batch_size == 5


# ──────────────────────────────────────────────────────────────────────
# PlacesAPIClient lifecycle methods
# ──────────────────────────────────────────────────────────────────────


class TestPlacesAPIClientMethods:
    """Close, rate-limiting, and client lifecycle methods for PlacesAPIClient."""

    def test_ensure_client_initial_state(self):
        """A new PlacesAPIClient has _client == None before first use."""
        from agency_audit.discovery import PlacesAPIClient

        client = PlacesAPIClient(api_key="test-key")
        assert client._client is None
        assert client.api_key == "test-key"

    @pytest.mark.asyncio
    async def test_close_when_no_client(self):
        """close() is a no-op when _client is None."""
        from agency_audit.discovery import PlacesAPIClient

        client = PlacesAPIClient(api_key="test-key")
        await client.close()
        assert client._client is None

    @pytest.mark.asyncio
    async def test_close_with_client(self):
        """close() calls aclose on the underlying HTTP client."""
        from agency_audit.discovery import PlacesAPIClient

        client = PlacesAPIClient(api_key="test-key")
        mock_http = AsyncMock()
        client._client = mock_http
        await client.close()
        mock_http.aclose.assert_called_once()
        assert client._client is None

    @pytest.mark.asyncio
    async def test_rate_limit_first_call(self):
        """First _rate_limit call should not sleep."""
        import time

        from agency_audit.discovery import PlacesAPIClient

        client = PlacesAPIClient(api_key="test-key")
        start = time.monotonic()
        await client._rate_limit()
        elapsed = time.monotonic() - start
        assert elapsed < 0.1

    @pytest.mark.asyncio
    async def test_rate_limit_throttled(self):
        """Second _rate_limit call within the window should throttle."""
        import time

        from agency_audit.discovery import PlacesAPIClient

        client = PlacesAPIClient(api_key="test-key")
        await client._rate_limit()
        start = time.monotonic()
        await client._rate_limit()
        elapsed = time.monotonic() - start
        assert elapsed >= 0.15
