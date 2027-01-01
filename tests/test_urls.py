"""Tests for the website key (registrable domain), its overrides and the URL cleaner."""

from __future__ import annotations

import asyncpg
import pytest

from agency_audit.urls import (
    NO_OVERRIDES,
    IdentityRules,
    clean_website_url,
    display_domain,
    is_excluded,
    is_home_host,
    load_identity_rules,
    override_domain,
    registrable_domain,
    website_key,
    website_url,
)

#: The overrides that migrations 016 and 017 seed (test_seeded_identity_rules).
RULES = IdentityRules(
    excluded_domains=frozenset(
        {
            "idealista.com",
            "fotocasa.es",
            "habitaclia.com",
            "facebook.com",
            "instagram.com",
            "linkedin.com",
            "linktr.ee",
            "youtube.com",
            "tiktok.com",
            "twitter.com",
            "bit.ly",
            "wa.me",
            "whatsapp.com",
            "t.me",
            "immoweb.be",
            "airbnb.com",
            "biv.be",
            "google.com",
        }
    ),
    split_by_subdomain=frozenset(
        {
            "webnode.es",
            "ueniweb.com",
            "wordpress.com",
            "negocio.site",
            "blogspot.com.es",
            "weebly.com",
        }
    ),
    split_by_country=frozenset({"engelvoelkers.com"}),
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
    assert {website_key(url, rules=RULES) for url in HEYLEN} == {"heylenvastgoed.be"}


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
    assert website_key(variant, rules=RULES) == "heylenvastgoed.be"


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
        # A URL in the query is no scheme of the URL.
        ("agency.bg/?ref=https://x.com", "agency.bg"),
    ],
)
def test_key_is_the_registrable_domain(url: str, key: str) -> None:
    assert website_key(url, rules=RULES) == key
    assert registrable_domain(url) == key


@pytest.mark.parametrize(
    ("url", "key"),
    [
        # Private section of the Public Suffix List: each subdomain is a website.
        ("https://foo.wixsite.com/agency", "foo.wixsite.com"),
        ("https://foo.lovable.app/", "foo.lovable.app"),
        # split_by_subdomain overrides.
        ("https://foo.webnode.es", "foo.webnode.es"),
        ("https://www.foo.webnode.es/contacto", "foo.webnode.es"),
        ("https://foo.ueniweb.com/", "foo.ueniweb.com"),
    ],
)
def test_hosting_platform_subdomains_are_separate_websites(url: str, key: str) -> None:
    assert website_key(url, rules=RULES) == key


def test_split_by_country_domain_is_keyed_by_the_country_of_the_place() -> None:
    url = "https://www.engelvoelkers.com/es/madrid"
    assert website_key(url, "ES", rules=RULES) == "engelvoelkers.com|ES"
    assert website_key(url, "es", rules=RULES) == "engelvoelkers.com|ES"
    assert (
        website_key("https://www.engelvoelkers.com/de/berlin", "DE", rules=RULES)
        == "engelvoelkers.com|DE"
    )
    assert website_key(url, rules=RULES) == "engelvoelkers.com"
    # The country counts only for a domain listed under split_by_country.
    assert website_key("https://www.jll.es/", "ES", rules=RULES) == "jll.es"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://foo.wixsite.com/", "https://bar.wixsite.com/"),
        ("https://jll.es/", "https://jll.fr/"),
    ],
)
def test_different_websites_keep_different_keys(first: str, second: str) -> None:
    assert website_key(first, rules=RULES) != website_key(second, rules=RULES)


def test_an_internationalized_domain_is_keyed_by_its_ascii_form() -> None:
    assert website_key("https://bücher.de/x", rules=RULES) == "xn--bcher-kva.de"
    assert website_key("https://xn--bcher-kva.de/", rules=RULES) == "xn--bcher-kva.de"
    assert website_key("https://ex_ample.com/", rules=RULES) == "ex_ample.com"


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("http://promoqueespaña.com/", "xn--promoqueespaa-tkb.com"),
        ("https://WWW.BÜCHER.de.", "xn--bcher-kva.de"),
        ("https://ｗｗｗ.bücher.de/", "xn--bcher-kva.de"),
        ("https://maklerin.bücher.de/", "xn--bcher-kva.de"),
        ("https://пример.рф/", "xn--e1afmkfd.xn--p1ai"),
        ("https://ex_ample.com.", "ex_ample.com"),
        ("https://ex_ample.bücher.de/", "xn--bcher-kva.de"),
        ("https://ex_ample.bücher\u3002de/", "xn--bcher-kva.de"),
        ("https://i❤.ws/", "xn--i-7iq.ws"),
        ("https://ex_ämple.de/", "xn--ex_mple-7wa.de"),
        ("https://EX_ÄMPLE.de/", "xn--ex_mple-7wa.de"),
        ("https://ｅｘ＿ａｍｐｌｅ.com/", "ex_ample.com"),
    ],
)
def test_an_internationalized_domain_gives_the_registrable_domain_of_its_ascii_form(
    url: str, key: str
) -> None:
    assert website_key(url, rules=RULES) == key


def test_a_host_refused_by_uts46_stays_lowercase() -> None:
    # U+2488 DIGIT ONE FULL STOP is disallowed by UTS #46.
    assert website_key("https://\u2488bücher.de/", rules=RULES) == "\u2488bücher.de"


def test_the_other_labels_are_converted_when_one_is_refused() -> None:
    # U+2488 is disallowed by UTS #46; the ASCII label ex_ample stays as it is,
    # though the IDNA2008 checks of idna refuse its underscore.
    assert website_key("https://\u2488.bücher.de/", rules=RULES) == "xn--bcher-kva.de"
    assert is_home_host("https://ex_ample.bücher.de/") is False
    assert website_key("https://ex_ample.bücher.de/", rules=RULES) == website_key(
        "https://bücher.de/", rules=RULES
    )


@pytest.mark.parametrize(
    ("unicode", "punycode"),
    [
        # idna.encode refuses U+2764 by IDNA2008 and the underscore; UTS #46
        # maps both, and the key is that mapping, punycoded.
        ("https://i❤.ws/", "https://xn--i-7iq.ws/"),
        ("https://ex_ämple.de/", "https://xn--ex_mple-7wa.de/"),
        ("https://ex_ample.ex_ämple.de/", "https://xn--ex_mple-7wa.de/"),
    ],
)
def test_a_label_refused_by_idna_keys_as_its_punycode_spelling(unicode: str, punycode: str) -> None:
    assert website_key(unicode, rules=RULES) == website_key(punycode, rules=RULES)
    assert override_domain(unicode) == override_domain(punycode)


def test_an_internationalized_home_host() -> None:
    assert is_home_host("https://www.bücher.de/")
    assert not is_home_host("https://maklerin.bücher.de/")


@pytest.mark.parametrize(
    ("domain", "shown"),
    [
        ("xn--bcher-kva.de", "bücher.de"),
        ("xn--e1afmkfd.xn--p1ai", "пример.рф"),
        ("sothebysrealty.com", "sothebysrealty.com"),
        ("ex_ample.com", "ex_ample.com"),
        ("xn--zz.com", "xn--zz.com"),
    ],
)
def test_display_domain_shows_an_internationalized_domain_in_unicode(
    domain: str, shown: str
) -> None:
    assert display_domain(domain) == shown


def test_hosts_without_registrable_domain_are_kept() -> None:
    assert website_key("http://127.0.0.1:8000/x", rules=RULES) == "127.0.0.1"
    assert website_key("http://localhost/", rules=RULES) == "localhost"


@pytest.mark.parametrize(
    ("url", "domain"),
    [
        ("https://www.SothebysRealty.com/es/madrid", "sothebysrealty.com"),
        ("webnode.es", "webnode.es"),
        ("foo.wixsite.com", "foo.wixsite.com"),
        ("https://www.bücher.de/impressum", "xn--bcher-kva.de"),
        ("https://ex_ample.bücher.de/", "xn--bcher-kva.de"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
        ("https://i❤.ws/", "xn--i-7iq.ws"),
    ],
)
def test_override_domain_is_the_registrable_domain(url: str, domain: str) -> None:
    assert override_domain(url) == domain


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("  ", "not a domain"),
        ("sothebysrealty", "not a registrable domain"),
        ("Sotheby's Realty", "not a registrable domain"),
        ("x y.com", "not a registrable domain"),
        ("wixsite.com", "not a registrable domain"),
        ("http://127.0.0.1/", "not a registrable domain"),
        ("localhost", "not a registrable domain"),
    ],
)
def test_override_domain_refuses_a_host_without_registrable_domain(url: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        override_domain(url)


def test_a_url_without_host_is_its_own_key() -> None:
    assert website_key("/contact?utm_source=gmb", rules=RULES) == "/contact"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.idealista.com/pro/agency/",
        "https://es-es.facebook.com/agency",
        "https://www.instagram.com/agency/",
        "https://linktr.ee/agency",
        "https://www.fotocasa.es/es/inmobiliaria-x/",
        "facebook.com/sharer.php?u=https://agency.bg",
    ],
)
def test_portals_and_social_networks_are_excluded(url: str) -> None:
    assert is_excluded(url, rules=RULES)


def test_agency_websites_are_not_excluded() -> None:
    assert not is_excluded("https://madrid68.tecnocasa.es/", rules=RULES)


async def test_seeded_identity_rules(db_conn: asyncpg.Connection) -> None:
    assert await load_identity_rules(db_conn) == RULES


def test_split_by_subdomain_lists_only_platforms_missing_from_the_psl() -> None:
    """A platform in the PSL private section needs no override (wixsite.com, lovable.app)."""
    for domain in RULES.split_by_subdomain:
        assert registrable_domain(f"https://foo.{domain}/") == domain
    for domain in ("wixsite.com", "lovable.app"):
        assert registrable_domain(f"https://foo.{domain}/") == f"foo.{domain}"


async def test_load_identity_rules_reads_the_stored_overrides(db_conn: asyncpg.Connection) -> None:
    await db_conn.execute("DELETE FROM website_identity_overrides")
    assert await load_identity_rules(db_conn) == NO_OVERRIDES
    await db_conn.execute(
        "INSERT INTO website_identity_overrides (rule, domain)"
        " VALUES ('excluded_domains', 'portal.es'), ('split_by_country', 'group.com')"
    )
    assert await load_identity_rules(db_conn) == IdentityRules(
        excluded_domains=frozenset({"portal.es"}), split_by_country=frozenset({"group.com"})
    )


def test_without_overrides_a_website_is_its_registrable_domain() -> None:
    assert website_key("https://foo.webnode.es/", rules=NO_OVERRIDES) == "webnode.es"
    assert website_key("https://www.engelvoelkers.com/es", "ES", rules=NO_OVERRIDES) == (
        "engelvoelkers.com"
    )
    assert website_url("https://www.engelvoelkers.com/es", rules=NO_OVERRIDES) == (
        "https://www.engelvoelkers.com/"
    )
    assert not is_excluded("https://www.idealista.com/", rules=NO_OVERRIDES)


def test_clean_url_removes_only_tracking_and_fragment() -> None:
    assert clean_website_url(HEYLEN[2]) == "https://www.heylenvastgoed.be/"
    assert (
        clean_website_url("http://www.era.be/fr/era-chatelain?utm_campaign=x&lang=fr#top")
        == "http://www.era.be/fr/era-chatelain?lang=fr"
    )
    assert clean_website_url("https://x.be/?id=123") == "https://x.be/?id=123"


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
        # A URL without a scheme is a host and a path, and stays without a scheme.
        ("agency.bg/x?utm_source=x", "agency.bg/"),
        ("www.redpiso.es/oficina/madrid-retiro", "www.redpiso.es/"),
        ("www.redpiso.es/oficina?next=https://x.com/", "www.redpiso.es/"),
        ("agency.bg", "agency.bg"),
        ("engelvoelkers.com/es/madrid", "engelvoelkers.com/es/madrid"),
        ("", ""),
    ],
)
def test_website_url_is_the_home_page_of_the_host(url: str, address: str) -> None:
    assert website_url(url, rules=RULES) == address


def test_is_home_host() -> None:
    assert is_home_host("https://www.tecnocasa.es/x")
    assert is_home_host("http://tecnocasa.es")
    assert not is_home_host("https://madrid68.tecnocasa.es/")
    assert not is_home_host("https://foo.webnode.es/")
    assert not is_home_host("")
    assert is_home_host("tecnocasa.es/madrid")
    assert not is_home_host("madrid68.tecnocasa.es/x")
