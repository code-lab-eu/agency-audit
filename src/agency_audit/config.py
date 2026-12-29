"""Application configuration via pydantic-settings.

All configurable values live here with sensible defaults.
Secrets (API tokens, passwords) default to empty strings -- production
deployments MUST set them via environment variables or .env file.

A .env file in the working directory is loaded automatically by pydantic-settings.
Copy .env.example to .env and fill in the required values.

Environment variables are prefixed with AGENCY_AUDIT_ (e.g. AGENCY_AUDIT_PG_HOST).
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENCY_AUDIT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # A podman secret created from `openssl rand ... | podman secret create`
        # keeps the trailing newline, which would end up in the password.
        str_strip_whitespace=True,
    )

    # -- PostgreSQL connection ------------------------------------------------
    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_user: str = "agency_audit"
    pg_password: str = ""
    pg_database: str = "agency_audit"

    # -- PostgreSQL pool tuning -----------------------------------------------
    pg_pool_min_size: int = 2
    pg_pool_max_size: int = 10
    pg_pool_command_timeout: int = 30

    # -- Cities (Overture Maps divisions) -------------------------------------
    # Every locality of a country is imported; the cities of at least this
    # population come first in the audit order and make the dashboard city list.
    city_min_population: int = 25000
    # Overture release read by `agency-audit import-cities`, e.g. "2026-11-18.0";
    # empty for the latest release of the STAC catalog.
    overture_release: str = ""

    # -- DuckDB (Overture reads and the city lookup) --------------------------
    # DuckDB takes 80% of the RAM and every core by default. The city lookup of
    # a country (agency_audit.cities.locate) needs more memory with more
    # threads: Spain passes with 2GB and 4 threads, and fails with 3GB and 16.
    duckdb_memory_limit: str = "4GB"
    duckdb_threads: int = 4

    # -- Discovery sources ----------------------------------------------------
    # The sources whose places `agency-audit tick`, `discover`, `run` and
    # `run-all` refresh, per country, in this order
    # (agency_audit.sources.SOURCES); a JSON list in the environment, e.g.
    # AGENCY_AUDIT_DISCOVERY_SOURCES='["overture"]'.
    discovery_sources: list[str] = ["overture", "osm"]
    # A refresh that finds fewer places than this share of those the source has
    # in the country fails and changes nothing: it would delete the rest, with
    # their websites and audits. 0 turns the check off, for a drop that is real.
    refresh_min_found_ratio: float = 0.5
    # The directory where the OpenStreetMap refresh downloads the Geofabrik
    # extract of a country (Germany: 4.9 GB), deleted after the import; empty
    # for the temporary directory of the system (TMPDIR).
    osm_download_dir: str = ""

    # -- Audit HTTP defaults --------------------------------------------------
    user_agent: str = "AgencyAuditBot/1.0"
    audit_timeout: int = 30
    robots_timeout: int = 10
    audit_http_timeout: int = 15
    sitemap_timeout: int = 20
    socket_connect_timeout: int = 10
    audit_concurrency: int = 5
    # Seconds after which the audit of one website, retries included, is stopped
    # and counts as failed: in `agency-audit tick`, `run`, `run-all`, `reaudit` and
    # the dashboard. The timeouts above limit one request or one read, not the
    # number of requests or the length of an answer. Of 198 audits in production
    # the longest took 280 s.
    audit_max_seconds: int = 900

    # -- Row claims -----------------------------------------------------------
    # Age after which a website being audited is taken to belong to a killed
    # worker and returns to 'failed' when its last 3 audits failed, else to
    # 'pending' when it has no previous audit, else to 'audited'.
    claim_timeout_minutes: int = 120

    # -- Tick -----------------------------------------------------------------
    # Websites audited by one `agency-audit tick` run: new audits first, then
    # re-audits with what the new audits left.
    tick_audit_limit: int = 100
    # Age in days of the last audit of a website after which `agency-audit
    # tick`, `run`, `run-all` and `reaudit` re-audit it.
    reaudit_days: int = 180

    # -- Playwright browser fetcher -------------------------------------------
    playwright_timeout_ms: int = 30000
    playwright_wait_seconds: float = 3.0

    # -- Web dashboard server -------------------------------------------------
    serve_host: str = "127.0.0.1"
    serve_port: int = 8000
    # Base of the links back to the dashboard, such as in Phorge tasks.
    base_url: str = "http://agencyaudit.lan"

    # -- Phorge (scraping tasks) ----------------------------------------------
    phorge_url: str = "https://phorge.code-lab.eu"
    # Conduit API token of the agency-audit bot account; empty disables tasks.
    phorge_api_token: str = ""
    # Project "Real estate scraper".
    phorge_project_phid: str = "PHID-PROJ-xytrk33ubviwsqywwdrt"
    phorge_repository: str = "code-lab-eu/real_estate_scraper"

    # -- Sign-in with Phorge (agency_audit.web.auth) ---------------------------
    # The OAuth application "Agency Audit" in Phorge; its redirect URI is
    # base_url + "/auth/callback". Empty: nobody can sign in.
    phorge_oauth_client_id: str = ""
    phorge_oauth_client_secret: str = ""
    # The key that signs the session cookies of the dashboard. Empty: a random key
    # made at the start of the app, so that every session ends at a restart.
    session_secret: str = ""

    # -- Scoring config -------------------------------------------------------
    scoring_config_path: str = ""

    # Structured JSON logging
    log_level: str = "INFO"
    log_format: str = "json"  # "json" or "console"

    @property
    def dsn(self) -> str:
        """Asyncpg connection DSN with URL-encoded credentials."""
        user = quote(self.pg_user, safe="")
        auth = user
        if self.pg_password:
            auth = f"{user}:{quote(self.pg_password, safe='')}"
        return f"postgresql://{auth}@{self.pg_host}:{self.pg_port}/{self.pg_database}"

    # -- Validation -----------------------------------------------------------

    @model_validator(mode="after")
    def _validate_critical_settings(self) -> Settings:
        """Log warnings for settings that are empty/default in production.

        This does NOT hard-fail at import time because config is loaded
        by every module -- even during testing where DB/API aren't needed.
        Call ``settings.ensure_ready_for(...)`` at the appropriate entry
        point to fail fast when a required capability is missing.
        """
        if not self.pg_password:
            logger.info(
                "AGENCY_AUDIT_PG_PASSWORD is not set -- "
                "using password-less authentication (fine for local dev, "
                "not recommended for production)"
            )
        if self.audit_timeout <= 0:
            logger.warning(
                "AGENCY_AUDIT_AUDIT_TIMEOUT is %d -- must be positive; "
                "audits may fail with timeout errors",
                self.audit_timeout,
            )
        if self.pg_pool_min_size < 1:
            logger.warning(
                "AGENCY_AUDIT_PG_POOL_MIN_SIZE is %d -- must be >= 1; "
                "using default min pool size of 2",
                self.pg_pool_min_size,
            )
        return self

    def ensure_ready_for(self, capability: str) -> None:
        """Fail fast if required configuration for *capability* is missing.

        Capabilities:
            ``"db"``       -- PostgreSQL connectivity
            ``"audit"``    -- Audit pipeline (checks timeouts are reasonable)
        """
        checks: list[tuple[Any, str, str]] = []

        if capability == "db":
            try:
                from urllib.parse import urlparse

                parsed = urlparse(self.dsn)
                if not parsed.hostname:
                    checks.append((self.pg_host, "pg_host is empty or invalid", "pg_host"))
            except Exception:
                checks.append((self.dsn, f"DSN '{self.dsn}' is not parseable", "DSN"))

        if capability == "audit":
            if self.audit_timeout < 1:
                checks.append(
                    (
                        self.audit_timeout,
                        "audit_timeout must be >= 1",
                        "audit_timeout",
                    )
                )
            if self.audit_concurrency < 1:
                checks.append(
                    (
                        self.audit_concurrency,
                        "audit_concurrency must be >= 1",
                        "audit_concurrency",
                    )
                )

        if checks:
            missing = "; ".join(f"{name}: {reason}" for (_, reason, name) in checks)
            raise RuntimeError(f"Configuration validation failed: {missing}")


settings = Settings()
