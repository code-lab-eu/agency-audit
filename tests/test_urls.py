"""Tests for the website key (registrable domain), its overrides and the URL cleaner."""

from __future__ import annotations

from pathlib import Path

import pytest

from agency_audit.urls import (
    IdentityRules,
    clean_website_url,
    identity_rules,
    is_excluded,
    is_home_host,
    is_maps_only_url,
    load_identity_rules,
    path_key,
    registrable_domain,
    website_key,
    website_url,
)

HEYLEN = (
    "https://www.heylenvastgoed.be/?utm_source=organic&utm_medium=google+my+business"
    "&utm_campaign=gmb+antwerpen",
    "https://www.heylenvastgoed.be/?utm_source=organic&utm_medium=google+my+business"
    "&utm_campaign=gmb+antwerpen+%27t+zand",
    "https://www.heylenvastgoed.be/?utm_source=organic&utm_medium=google+my+business"
    "&utm_campaign=gmb+hasselt&utm_id=google",
)


def test_branch_tracking_links_give_one_key() -> None:
    assert {website_key(url) for url in HEYLEN} == {"heylenvastgoed.be"}


@pytest.mark.parametrize(
    "variant",
    [
        "https://www.heylenvastgoed.be/",
        "http://www.heylenvastgoed.be",
        "https://heylenvastgoed.be",
        "HTTPS://WWW.HeylenVastgoed.BE/",
        "https://www.heylenvastgoed.be/#contact",
        "https://www.heylenvastgoed.be:443/",
        "http://www.heylenvastgoed.be:80",
        "https://www.heylenvastgoed.be/?gclid=abc&fbclid=def",
        "  https://www.heylenvastgoed.be/  ",
    ],
)
def test_spelling_variants_give_one_key(variant: str) -> None:
    assert website_key(variant) == "heylenvastgoed.be"


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://madrid68.tecnocasa.es/x", "tecnocasa.es"),
        ("https://www.tecnocasa.es/", "tecnocasa.es"),
        ("https://www.redpiso.es/oficina/madrid-retiro?utm_source=gmb", "redpiso.es"),
        ("https://es.remax.es/agentes", "remax.es"),
        ("https://www.engelvoelkers.com/be/nl/shops/antwerpen-centrum", "engelvoelkers.com"),
        ("https://www.example.co.uk/branch", "example.co.uk"),
        ("https://example.com:8080/", "example.com"),
        ("https://www.x.be:abc/", "x.be"),
        ("https://WWW.Tecnocasa.ES./", "tecnocasa.es"),
        ("tecnocasa.es/madrid", "tecnocasa.es"),
        ("tecnocasa.es/madrid//centro", "tecnocasa.es"),
        ("//madrid68.tecnocasa.es/", "tecnocasa.es"),
    ],
)
def test_key_is_the_registrable_domain(url: str, key: str) -> None:
    assert website_key(url) == key
    assert registrable_domain(url) == key


@pytest.mark.parametrize(
    ("url", "key"),
    [
        # Private section of the Public Suffix List: each subdomain is a website.
        ("https://foo.wixsite.com/agency", "foo.wixsite.com"),
        ("https://foo.lovable.app/", "foo.lovable.app"),
        # split_by_subdomain in website_identity.yaml.
        ("https://foo.webnode.es", "foo.webnode.es"),
        ("https://www.foo.webnode.es/contacto", "foo.webnode.es"),
        ("https://foo.ueniweb.com/", "foo.ueniweb.com"),
    ],
)
def test_hosting_platform_subdomains_are_separate_websites(url: str, key: str) -> None:
    assert website_key(url) == key


def test_split_by_country_domain_is_keyed_by_the_country_of_the_place() -> None:
    url = "https://www.engelvoelkers.com/es/madrid"
    assert website_key(url, "ES") == "engelvoelkers.com|ES"
    assert website_key(url, "es") == "engelvoelkers.com|ES"
    assert website_key("https://www.engelvoelkers.com/de/berlin", "DE") == "engelvoelkers.com|DE"
    assert website_key(url) == "engelvoelkers.com"
    # The country counts only for a domain listed under split_by_country.
    assert website_key("https://www.jll.es/", "ES") == "jll.es"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://maps.google.com/?cid=A", "https://maps.google.com/?cid=B"),
        (
            "https://www.google.com/maps/place/?q=place_id:A",
            "https://www.google.com/maps/place/?q=place_id:B",
        ),
        ("https://foo.wixsite.com/", "https://bar.wixsite.com/"),
        ("https://jll.es/", "https://jll.fr/"),
    ],
)
def test_different_websites_keep_different_keys(first: str, second: str) -> None:
    assert website_key(first) != website_key(second)


def test_placeholder_urls_of_places_without_website_keep_the_path_key() -> None:
    url = "https://maps.google.com/?cid=123&utm_source=x"
    assert website_key(url) == path_key(url) == "maps.google.com?cid=123"


def test_hosts_without_registrable_domain_are_kept() -> None:
    assert website_key("http://127.0.0.1:8000/x") == "127.0.0.1"
    assert website_key("http://localhost/") == "localhost"


def test_path_key_keeps_path_case_and_other_parameters_sorted() -> None:
    assert path_key("https://www.era.be/fr/ERA-Chatelain/?utm_campaign=x&b=2&a=1") == (
        "era.be/fr/ERA-Chatelain?a=1&b=2"
    )
    assert path_key("https://x.be/?b=2&a=1") == path_key("https://x.be/?a=1&b=2")


def test_path_key_does_not_decode_query_segments() -> None:
    assert path_key("https://x.be/?q=a%20b") == "x.be?q=a%20b"


def test_path_key_survives_an_invalid_port() -> None:
    assert path_key("https://www.x.be:abc/") == "x.be:abc"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.idealista.com/pro/agency/",
        "https://es-es.facebook.com/agency",
        "https://www.instagram.com/agency/",
        "https://linktr.ee/agency",
        "https://www.fotocasa.es/es/inmobiliaria-x/",
    ],
)
def test_portals_and_social_networks_are_excluded(url: str) -> None:
    assert is_excluded(url)


def test_agency_websites_are_not_excluded() -> None:
    assert not is_excluded("https://madrid68.tecnocasa.es/")
    assert not is_excluded("https://maps.google.com/?cid=1")


def test_shipped_identity_rules() -> None:
    rules = identity_rules()
    assert {"idealista.com", "facebook.com", "linktr.ee"} <= rules.excluded_domains
    assert rules.split_by_subdomain == {"webnode.es", "ueniweb.com"}
    assert rules.split_by_country == {"engelvoelkers.com"}


def test_split_by_subdomain_lists_only_platforms_missing_from_the_psl() -> None:
    """A platform in the PSL private section needs no override (wixsite.com, lovable.app)."""
    for domain in identity_rules().split_by_subdomain:
        assert registrable_domain(f"https://foo.{domain}/") == domain
    for domain in ("wixsite.com", "lovable.app"):
        assert registrable_domain(f"https://foo.{domain}/") == f"foo.{domain}"


def test_load_identity_rules_lowercases_and_defaults_missing_lists(tmp_path: Path) -> None:
    path = tmp_path / "website_identity.yaml"
    path.write_text("excluded_domains:\n  - Portal.ES\nsplit_by_country:\n", encoding="utf-8")
    assert load_identity_rules(path) == IdentityRules(excluded_domains=frozenset({"portal.es"}))
    path.write_text("", encoding="utf-8")
    assert load_identity_rules(path) == IdentityRules()


def test_clean_url_removes_only_tracking_and_fragment() -> None:
    assert clean_website_url(HEYLEN[2]) == "https://www.heylenvastgoed.be/"
    assert (
        clean_website_url("http://www.era.be/fr/era-chatelain?utm_campaign=x&lang=fr#top")
        == "http://www.era.be/fr/era-chatelain?lang=fr"
    )
    assert clean_website_url("https://maps.google.com/?cid=123") == (
        "https://maps.google.com/?cid=123"
    )


def test_is_maps_only_url() -> None:
    assert is_maps_only_url("https://maps.google.com/?cid=ChIJoR3C94XDw0cRxbuBuURXuwo")
    assert not is_maps_only_url("https://www.heylenvastgoed.be/")
    assert not is_maps_only_url("https://maps.google.com/maps/place/x")


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("https://www.redpiso.es/oficina/madrid-retiro?utm_source=x", "https://www.redpiso.es/"),
        ("http://madrid68.tecnocasa.es/x#top", "http://madrid68.tecnocasa.es/"),
        ("https://agency.bg:8443/en?lang=en", "https://agency.bg:8443/"),
        ("https://agency.bg", "https://agency.bg"),
        ("https://foo.webnode.es/contacto", "https://foo.webnode.es/"),
        # The path of a split_by_country domain is the country entity.
        (
            "https://www.engelvoelkers.com/es/madrid?utm_source=x",
            "https://www.engelvoelkers.com/es/madrid",
        ),
        # The query of a placeholder names the place.
        ("https://maps.google.com/?cid=123", "https://maps.google.com/?cid=123"),
        ("agency.bg/x", "agency.bg/x"),
    ],
)
def test_website_url_is_the_home_page_of_the_host(url: str, address: str) -> None:
    assert website_url(url) == address


def test_is_home_host() -> None:
    assert is_home_host("https://www.tecnocasa.es/x")
    assert is_home_host("http://tecnocasa.es")
    assert not is_home_host("https://madrid68.tecnocasa.es/")
    assert not is_home_host("https://foo.webnode.es/")
    assert not is_home_host("")
