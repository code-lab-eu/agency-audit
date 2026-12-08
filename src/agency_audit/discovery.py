"""
Google Maps Places discovery pipeline for agency-audit.

Discovers real estate agencies per city using the Google Maps Places API
(Text Search), which requires an API key.

Reports findings to the agency-audit MCP database.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import httpx

from agency_audit.claims import claim_next_city
from agency_audit.config import settings
from agency_audit.db import get_pool
from agency_audit.discovery_geo import Rectangle, is_saturated, subdivide
from agency_audit.places import Place, log_found, record_place
from agency_audit.urls import clean_website_url

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────

# Local-language query templates for real estate agencies
# Key = country ISO code, Value = list of search queries (primary first)
COUNTRY_QUERIES: dict[str, list[str]] = {
    "BG": ["Агенция за недвижими имоти", "брокер на недвижими имоти"],
    "GB": ["estate agent", "real estate agent", "property agent"],
    "IE": ["estate agent", "property agent"],
    "DE": ["Immobilienmakler", "Makler"],
    "AT": ["Immobilienmakler", "Makler"],
    "CH": ["Immobilienmakler", "Immobilienbüro"],
    "FR": ["agent immobilier", "agence immobilière"],
    "IT": ["agenzia immobiliare", "immobiliare"],
    "ES": ["inmobiliaria", "agencia inmobiliaria"],
    "PT": ["imobiliária", "agente imobiliário"],
    "NL": ["makelaar", "vastgoedmakelaar"],
    "BE": ["makelaar", "immobiliënkantoor"],
    "LU": ["immobilienmakler", "makler"],
    "PL": ["biuro nieruchomości", "agenci nieruchomości"],
    "CZ": ["realitní kancelář", "makléř"],
    "SK": ["realitná kancelária", "maklér"],
    "HU": ["ingatlanügynökség", "ingatlanközvetítő"],
    "RO": ["agentie imobiliara", "imobiliare"],
    "HR": ["agencija za nekretnine", "posrednik u prometu nekretnina"],
    "RS": ["agencija za nekretnine", "posrednik"],
    "BA": ["agencija za nekretnine", "posrednik"],
    "SI": ["nepremičninska agencija", "nepremičninski posrednik"],
    "ME": ["agencija za nekretnine"],
    "MK": ["агенција за недвижности"],
    "AL": ["agjenci imobiliare", "ndërmjetës imobiliar"],
    "XK": ["agenci për pasuri të paluajtshme"],
    "GR": ["μεσιτικό γραφείο", "κτηματομεσιτικό γραφείο"],
    "CY": ["μεσιτικό γραφείο", "estate agent"],
    "MT": ["aġenzija tal-proprjetà", "real estate agent"],
    "TR": ["emlakçı", "gayrimenkul danışmanı"],
    "DK": ["ejendomsmægler", "ejendomsmæglerfirma"],
    "NO": ["eiendomsmegler", "megler"],
    "SE": ["fastighetsmäklare", "mäklare"],
    "FI": ["kiinteistönvälittäjä", "välittäjä"],
    "EE": ["kinnisvaramaakler", "kinnisvarabüroo"],
    "LV": ["nekustamo īpašumu aģents", "mākleris"],
    "LT": ["nekilnojamojo turto agentūra", "makleris"],
    "MD": ["agentie imobiliara", "imobiliare"],
    "UA": ["агентство нерухомості", "рієлтор"],
    "BY": ["агентство недвижимости", "риелтор"],
    "RU": ["агентство недвижимости", "риелтор"],
    "IS": ["fasteignasali", "fasteignamiðlari"],
    "LI": ["immobilienmakler", "makler"],
    "SM": ["agenzia immobiliare"],
    "MC": ["agent immobilier", "agence immobilière"],
    "VA": ["agenzia immobiliare"],
}


@dataclass
class PlaceResult:
    """A discovered real estate agency from Google Maps."""

    place_id: str
    name: str
    formatted_address: str | None = None
    phone: str | None = None
    website: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rating: float | None = None
    user_ratings_total: int | None = None


@dataclass
class TextSearchResult:
    """Outcome of a (possibly paginated) Places Text Search.

    ``budget_truncated`` is True *only* when pagination stopped because the
    ``max_requests`` cap was reached while the API had already handed back a
    ``nextPageToken`` — i.e. a known next page existed but could not be
    fetched.  It is never set for a search that ran to natural completion or
    that stopped for any other reason (``max_results``, no further pages, a
    timeout).  Callers can therefore trust it as an explicit truncation
    signal rather than inferring truncation from request counts.
    """

    places: list[PlaceResult]
    budget_truncated: bool = False


# ──────────────────────────────────────────────────────────────────────
# Places API Client
# ──────────────────────────────────────────────────────────────────────


class PlacesAPIClient:
    """HTTP client for Google Maps Places API (New) Text Search.

    Uses the Places API (New) endpoint:
      POST https://places.googleapis.com/v1/places:searchText

    Requires an API key set via the AGENCY_AUDIT_GOOGLE_MAPS_API_KEY
    env var (or .env file).
    """

    BASE_URL = "https://places.googleapis.com/v1/places:searchText"

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key if api_key is not None else self._load_api_key()
        self._client: httpx.AsyncClient | None = None
        self._request_count = 0
        self._last_request_time = 0.0
        self.api_call_count = 0

    def _load_api_key(self) -> str:
        """Load API key from application settings (env var or .env)."""
        from agency_audit.config import settings

        return str(settings.google_maps_api_key)

    @property
    def available(self) -> bool:
        """Whether the API client can make requests."""
        return bool(self.api_key)

    async def _ensure_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=float(settings.places_api_timeout),
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": self.api_key,
                    "X-Goog-FieldMask": (
                        "places.id,places.displayName,places.formattedAddress,"
                        "places.internationalPhoneNumber,places.websiteUri,"
                        "places.location,places.rating,places.userRatingCount"
                    ),
                },
            )
        return self._client

    async def search_text(
        self,
        query: str,
        max_results: int | None = None,
        location_restriction: Rectangle | None = None,
        max_requests: int | None = None,
    ) -> TextSearchResult:
        """Search Google Maps Places API for a text query.

        Handles pagination up to max_results (default from settings,
        max 60 for Text Search, but we paginate across multiple requests).

        Args:
            query: Text search query (e.g. "real estate agent Sofia").
            max_results: Maximum number of results to return.
            location_restriction: Optional Rectangle bounding-box filter.
                When provided, emits ``locationRestriction.rectangle`` in
                the POST body.
            max_requests: Maximum number of paginated HTTP requests this
                call is allowed to make.  When set, the pagination loop
                stops after this many POSTs even if more results are
                available.  A value of 0 means the call is a no-op that
                returns an empty result without touching the API.

        Returns a TextSearchResult holding up to max_results PlaceResult
        objects and a ``budget_truncated`` flag (see TextSearchResult).
        """
        if max_results is None:
            max_results = settings.places_max_results

        if max_requests is not None and max_requests <= 0:
            return TextSearchResult(places=[])

        await self._rate_limit()

        client = await self._ensure_client()
        results: list[PlaceResult] = []
        next_page_token: str | None = None
        requests_made = 0
        budget_truncated = False

        while len(results) < max_results:
            if max_requests is not None and requests_made >= max_requests:
                # We only re-enter the loop when the previous page returned a
                # nextPageToken (otherwise we'd have broken below), so hitting
                # the request cap here means a known next page exists that we
                # are deliberately not fetching — a genuine budget truncation.
                budget_truncated = True
                break
            body: dict[str, Any] = {
                "textQuery": query,
                "pageSize": min(20, max_results - len(results)),
            }
            if location_restriction:
                body["locationRestriction"] = {
                    "rectangle": {
                        "low": {
                            "latitude": float(location_restriction.low_lat),
                            "longitude": float(location_restriction.low_lng),
                        },
                        "high": {
                            "latitude": float(location_restriction.high_lat),
                            "longitude": float(location_restriction.high_lng),
                        },
                    }
                }

            if next_page_token:
                body["pageToken"] = next_page_token
                # Rate limit between pages
                await asyncio.sleep(0.5)

            try:
                resp = await client.post(self.BASE_URL, json=body)
                self.api_call_count += 1
                requests_made += 1
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPStatusError as e:
                logger.error(f"Places API error {e.response.status_code}: {e.response.text}")
                raise
            except httpx.TimeoutException:
                logger.warning("Places API request timed out")
                break

            places = data.get("places", [])
            for p in places:
                loc = p.get("location", {})
                results.append(
                    PlaceResult(
                        place_id=p.get("id", ""),
                        name=p.get("displayName", {}).get("text", ""),
                        formatted_address=p.get("formattedAddress"),
                        phone=p.get("internationalPhoneNumber"),
                        website=p.get("websiteUri"),
                        latitude=loc.get("latitude"),
                        longitude=loc.get("longitude"),
                        rating=p.get("rating"),
                        user_ratings_total=p.get("userRatingCount"),
                    )
                )

            next_page_token = data.get("nextPageToken")
            if not next_page_token:
                break

        logger.info(f"Places API search '{query}': got {len(results)} results")
        return TextSearchResult(places=results[:max_results], budget_truncated=budget_truncated)

    async def _rate_limit(self):
        """Simple rate limiting — max 5 QPS for Text Search."""
        now = time.monotonic()
        elapsed = now - self._last_request_time
        min_interval = 1.0 / settings.places_rate_limit_qps
        if elapsed < min_interval:
            await asyncio.sleep(min_interval - elapsed)
        self._last_request_time = time.monotonic()
        self._request_count += 1

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None


# ──────────────────────────────────────────────────────────────────────
# Discovery Orchestrator
# ──────────────────────────────────────────────────────────────────────


def city_bounds(city: Mapping[str, Any]) -> Rectangle:
    """The bounding box of a city's area: the ``bbox_*`` columns of its ``cities`` row."""
    return Rectangle(
        low_lat=float(city["bbox_ymin"]),
        low_lng=float(city["bbox_xmin"]),
        high_lat=float(city["bbox_ymax"]),
        high_lng=float(city["bbox_xmax"]),
    )


class DiscoveryPipeline:
    """Orchestrates the discovery of real estate agencies across cities.

    Fetches cities via MCP get_next_city, searches Google Maps for
    agencies, and reports findings via MCP report_website.
    """

    def __init__(
        self,
        places_client: PlacesAPIClient | None = None,
        batch_size: int = 10,
    ):
        self.places = places_client or PlacesAPIClient()
        self.batch_size = batch_size
        self._pool = None

    async def _get_pool(self):
        if self._pool is None:
            self._pool = await get_pool()
        return self._pool

    async def search_tiled(
        self,
        query: str,
        city: Mapping[str, Any],
        max_calls: int | None = None,
    ) -> list[PlaceResult]:
        """Search the bounding box of the city's area recursively via tiled Text Search.

        The bounding box (:func:`city_bounds`) is subdivided into a quadtree.  A tile whose
        result count meets or exceeds ``places_tile_saturation_threshold``
        is subdivided into 4 quadrants and each is searched independently
        — up to ``places_tile_max_depth`` levels deep.  Tiles that return
        fewer results are kept as-is.

        A per-city API-call counter stops subdivision once
        *max_calls* is reached (defaults to ``places_max_calls_per_city``);
        skipped tiles are logged explicitly (not silently truncated).
        Results are deduplicated by ``place_id``.
        """
        bounds = city_bounds(city)
        call_count = 0
        skipped_tiles = 0
        truncated_tiles = 0
        effective_max_calls = (
            max_calls if max_calls is not None else settings.places_max_calls_per_city
        )
        max_depth = settings.places_tile_max_depth
        sat_threshold = settings.places_tile_saturation_threshold
        city_label = str(city.get("label", "unknown"))

        async def _search_recursive(
            tile: Rectangle,
            depth: int,
        ) -> list[PlaceResult]:
            nonlocal call_count, skipped_tiles, truncated_tiles

            if call_count >= effective_max_calls:
                skipped_tiles += 1
                return []

            remaining = effective_max_calls - call_count
            before = self.places.api_call_count
            search = await self.places.search_text(
                query=query,
                location_restriction=tile,
                max_requests=remaining,
            )
            after = self.places.api_call_count
            call_count += after - before
            results = search.places

            # search_text tells us explicitly whether pagination was cut off
            # because the request budget ran out with another page pending.
            # The saturation signal below is unreliable for such tiles, so
            # surface the truncation instead of guessing from request counts.
            if search.budget_truncated:
                truncated_tiles += 1
                logger.debug(
                    "Tiled search for %s: budget truncated pagination for tile "
                    "(depth=%d, %d results kept — more were available)",
                    city_label,
                    depth,
                    len(results),
                )

            if (
                is_saturated(len(results), sat_threshold)
                and depth < max_depth
                and call_count < effective_max_calls
            ):
                child_results: list[PlaceResult] = []
                for child in subdivide(tile):
                    child_results.extend(await _search_recursive(child, depth + 1))
                return results + child_results

            if (
                is_saturated(len(results), sat_threshold)
                and depth < max_depth
                and call_count >= effective_max_calls
            ):
                # Budget exhausted — children of this saturated tile are skipped.
                # Each would have hit the top-of-function guard and been counted
                # individually, so add 4 now.
                skipped_tiles += 4

            return results

        all_results = await _search_recursive(bounds, 0)

        if skipped_tiles > 0 or truncated_tiles > 0:
            parts = []
            if skipped_tiles > 0:
                parts.append(f"{skipped_tiles} tiles skipped")
            if truncated_tiles > 0:
                parts.append(f"{truncated_tiles} tiles budget-truncated")
            logger.warning(
                "Tiled search for %s: budget exhausted — %s",
                city_label,
                ", ".join(parts),
            )

        # Deduplicate by place_id, preserving first occurrence
        seen: set[str] = set()
        deduped: list[PlaceResult] = []
        for r in all_results:
            if r.place_id and r.place_id not in seen:
                deduped.append(r)
                seen.add(r.place_id)

        return deduped

    async def query_for_country(self, country_iso: str) -> list[str]:
        """Get search query templates for a country."""
        return COUNTRY_QUERIES.get(country_iso, ["real estate agent"])

    async def discover_city(self, city: Mapping[str, Any]) -> int:
        """Discover real estate agencies for a single city.

        Args:
            city: The ``cities`` row: id, label, country and the ``bbox_*``
                columns of its area.

        Returns:
            The number of agencies found and reported.
        """
        city_id = city["id"]
        city_label = city["label"]
        country_iso = city["country"]
        logger.info(f"Discovering agencies in {city_label}, {country_iso}")

        queries = await self.query_for_country(country_iso)

        found_places: list[PlaceResult] = []
        seen_place_ids: set[str] = set()

        # City-wide API-call budget — enforced ACROSS keywords, not reset per keyword
        city_max_calls = settings.places_max_calls_per_city

        for query in queries:
            # Build full search query
            search_query = f"{query} {city_label}"

            if city_max_calls <= 0:
                logger.warning(
                    f"City-wide API call budget exhausted for {city_label} "
                    f"({settings.places_max_calls_per_city} calls) — "
                    f"skipping remaining keywords"
                )
                break

            calls_before = self.places.api_call_count
            places: list[PlaceResult] = []
            try:
                if self.places.available:
                    places = await self.search_tiled(
                        query=search_query,
                        city=city,
                        max_calls=city_max_calls,
                    )
                else:
                    logger.warning(f"Places API not available for {city_label}")
                    break

                for p in places:
                    # Filter: must have a name and a not-yet-seen place_id
                    if p.place_id and p.place_id not in seen_place_ids and p.name:
                        found_places.append(p)
                        seen_place_ids.add(p.place_id)

                logger.info(
                    f"Query '{search_query}': found {len(places)} places, "
                    f"{len(found_places)} total unique"
                )

            except httpx.HTTPStatusError as e:
                # Hard auth / permission failure — abort the city so it
                # surfaces via the run_for_countries failure path rather
                # than being swallowed into an empty "done" with no signal.
                if e.response.status_code in (401, 403):
                    raise
                logger.error(f"Error searching '{search_query}': {e}")
                continue
            except Exception as e:
                logger.error(f"Error searching '{search_query}': {e}")
                continue
            finally:
                city_max_calls -= self.places.api_call_count - calls_before

        # Report to database
        reported = 0
        pool = await self._get_pool()
        for place in found_places:
            if not place.website:  # no website to scrape
                continue
            record = Place(
                source="google",
                source_id=place.place_id,
                url=place.website,
                name=place.name,
                address=place.formatted_address,
                phone=place.phone,
                lat=place.latitude,
                lng=place.longitude,
                city_id=city_id,
                raw=asdict(place),
            )
            async with pool.acquire() as conn:
                recorded = await record_place(conn, record)
                if recorded is None:  # a portal or social network, not an agency website
                    continue
                search_query = f"{place.name} @ {clean_website_url(place.website)}"
                await log_found(conn, record, recorded, search_query)
                reported += 1

        # Log discovery
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE cities SET discovery_status = 'done', discovery_error = NULL WHERE id = $1",
                city_id,
            )
            # Log city searched
            await conn.execute(
                """INSERT INTO discovery_log (city_id, agent, search_query, status)
                   VALUES ($1, $2, $3, 'searched')""",
                city_id,
                "google",
                ",".join(queries),
            )

        logger.info(f"{city_label}: reported {reported} agencies")
        return reported

    async def discover_claimed_city(self, city: Mapping[str, Any]) -> int:
        """Discover a city claimed for discovery; mark it ``failed`` if that fails.

        Args:
            city: The claimed ``cities`` row: id, label, country and the
                ``bbox_*`` columns of its area.

        Returns:
            The number of agencies found and reported.

        Raises:
            Exception: The discovery error, after the city is marked ``failed``
                with it as ``discovery_error``.
        """
        try:
            return await self.discover_city(city)
        except Exception as e:
            logger.error(
                "Discovery failed for city %s (id=%s): %s — marking as failed",
                city["label"],
                city["id"],
                e,
            )
            pool = await self._get_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE cities SET discovery_status = 'failed', discovery_error = $2"
                    " WHERE id = $1",
                    city["id"],
                    str(e),
                )
            raise

    async def run_for_countries(
        self,
        country_codes: list[str] | None = None,
        max_cities_per_country: int = 3,
    ) -> dict[str, Any]:
        """Run discovery for specified countries.

        Args:
            country_codes: List of ISO codes. If None, fetches from any country.
            max_cities_per_country: Max cities to process per country.

        Returns:
            Summary dict with stats.
        """
        pool = await self._get_pool()
        summary: dict[str, Any] = {
            "countries_processed": 0,
            "cities_processed": 0,
            "agencies_found": 0,
            "results": {},
        }

        # Get countries to process
        if country_codes:
            countries = country_codes
        else:
            rows = await pool.fetch(
                "SELECT DISTINCT country FROM cities"
                " WHERE discovery_status = 'pending' AND population >= $1",
                settings.city_min_population,
            )
            countries = [r["country"] for r in rows]

        for country in countries:
            country_summary = {"cities": 0, "agencies": 0}

            while country_summary["cities"] < max_cities_per_country:
                row = await claim_next_city(country)
                if row is None:
                    break

                try:
                    count = await self.discover_claimed_city(row)
                except Exception:
                    # Count the attempt toward the per-country cap so one
                    # Places API outage doesn't consume the entire pending queue.
                    country_summary["cities"] += 1
                    continue

                country_summary["cities"] += 1
                country_summary["agencies"] += count

            summary["cities_processed"] += country_summary["cities"]
            summary["agencies_found"] += country_summary["agencies"]
            summary["results"][country] = country_summary
            if country_summary["cities"] > 0:
                summary["countries_processed"] += 1

        return summary

    async def close(self):
        if self.places:
            await self.places.close()


# ──────────────────────────────────────────────────────────────────────
# CLI helper
# ──────────────────────────────────────────────────────────────────────


async def run_discovery(
    countries: list[str] | None = None,
    max_cities: int = 3,
) -> dict[str, Any]:
    """Run the discovery pipeline and return a summary."""
    pipeline = DiscoveryPipeline(batch_size=max_cities)
    if not pipeline.places.available:
        await pipeline.close()
        raise RuntimeError(
            "No Google Maps API key found. "
            "Set AGENCY_AUDIT_GOOGLE_MAPS_API_KEY in your environment or .env file."
        )
    try:
        summary = await pipeline.run_for_countries(
            country_codes=countries,
            max_cities_per_country=max_cities,
        )
        return summary
    finally:
        await pipeline.close()
