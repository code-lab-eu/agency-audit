"""Tests for the agency-audit package."""


def test_config_dsn():
    """Test that config DSN is constructed correctly with password."""
    from agency_audit.config import Settings

    s = Settings(
        pg_host="localhost",
        pg_port=5432,
        pg_user="testuser",
        pg_password="testpass",
        pg_database="testdb",
    )
    expected = "postgresql://testuser:***@localhost:5432/testdb"
    # Replace *** with actual password to match the real DSN
    expected = expected.replace("***", "testpass")
    assert s.dsn == expected


def test_config_dsn_no_password():
    """Test DSN without password."""
    from agency_audit.config import Settings

    s = Settings(
        pg_host="localhost",
        pg_port=5432,
        pg_user="testuser",
        pg_password="",
        pg_database="testdb",
    )
    assert s.dsn == "postgresql://testuser@localhost:5432/testdb"


def test_config_dsn_special_chars_in_password():
    """URL-encode special characters (@, :, /, %) in password."""

    from agency_audit.config import Settings

    password = "p@ss:word/with%chars"
    s = Settings(
        pg_host="localhost",
        pg_port=5432,
        pg_user="agency_audit",
        pg_password=password,
        pg_database="agency_audit",
    )
    # @ → %40, : → %3A, / → %2F, % → %25
    expected = "postgresql://agency_audit:p%40ss%3Aword%2Fwith%25chars@localhost:5432/agency_audit"
    assert s.dsn == expected


def test_config_dsn_special_chars_in_user():
    """URL-encode special characters (@, :, /, %) in username."""

    from agency_audit.config import Settings

    username = "us@r:n/me%"
    s = Settings(
        pg_host="localhost",
        pg_port=5432,
        pg_user=username,
        pg_password="plainpass",
        pg_database="testdb",
    )
    # @ → %40, : → %3A, / → %2F, % → %25
    expected = "postgresql://us%40r%3An%2Fme%25:plainpass@localhost:5432/testdb"
    assert s.dsn == expected


def test_city_slugify():
    """Test slug generation from city names."""
    from agency_audit.cities import slugify

    assert slugify("Sofia") == "sofia"
    assert slugify("Veliko Turnovo") == "veliko-turnovo"
    assert slugify("São Paulo") == "sao-paulo"
    assert slugify("Düsseldorf") == "dusseldorf"
    assert slugify("L'Hospitalet de Llobregat") == "lhospitalet-de-llobregat"
    assert slugify("Велико Търново") == "велико-търново"
    assert slugify("Район Централен") == "район-централен"
    assert slugify("Straße") == "straße"


def test_places_tiling_config_defaults() -> None:
    """Places tiling knobs load with their documented defaults."""
    from agency_audit.config import Settings

    s = Settings()
    assert s.places_tile_max_depth == 3
    assert s.places_tile_saturation_threshold == 60
    assert s.places_max_calls_per_city == 200


def test_places_tiling_config_env_override(monkeypatch) -> None:
    """Places tiling knobs honour AGENCY_AUDIT_* environment overrides."""
    from agency_audit.config import Settings

    monkeypatch.setenv("AGENCY_AUDIT_PLACES_TILE_MAX_DEPTH", "7")
    monkeypatch.setenv("AGENCY_AUDIT_PLACES_TILE_SATURATION_THRESHOLD", "80")
    monkeypatch.setenv("AGENCY_AUDIT_PLACES_MAX_CALLS_PER_CITY", "500")

    s = Settings()
    assert s.places_tile_max_depth == 7
    assert s.places_tile_saturation_threshold == 80
    assert s.places_max_calls_per_city == 500
