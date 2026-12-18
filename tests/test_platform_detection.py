"""Tests for the real estate platform detection of platform_detection.py.

All tests use synthetic HTML, shaped after the pages that confirmed the markers.
"""

from __future__ import annotations

import re

import pytest

from agency_audit.audit.models import PlatformResult
from agency_audit.audit.platform_detection import (
    PLATFORM_RULES,
    _hosts,
    detect_platform,
    platform_label,
)

ZABUN_PAGE = (
    "<html><body>"
    '<div class="property">'
    '<img src="https://files.zabun.be/photos/1.jpg"'
    ' srcset="https://files.zabun.be/photos/1-400.jpg 400w,'
    ' https://files.zabun.be/photos/1-800.jpg 800w">'
    "</div></body></html>"
)

WORDPRESS_PAGE = (
    "<html><head>"
    '<link rel="stylesheet" href="/wp-content/themes/twentytwentyfour/style.css">'
    '<link rel="https://api.w.org/" href="https://example.com/wp-json/">'
    '<link rel="alternate" href="https://example.com/wp-json/wp/v2/pages/9">'
    "</head><body>"
    '<img src="/wp-content/uploads/2026/01/house.jpg">'
    "</body></html>"
)


def test_zabun_srcset() -> None:
    """An image srcset on files.zabun.be gives the supported platform zabun."""
    result = detect_platform([ZABUN_PAGE])
    assert result.platform == "zabun"
    assert result.supported is True
    assert result.platform_marker == r"\.zabun\.be\b"


def test_wordpress_without_realty_theme() -> None:
    """A WordPress site without a realty theme has no platform."""
    assert detect_platform([WORDPRESS_PAGE]) == PlatformResult()
    assert detect_platform([]) == PlatformResult(None, None, None)


def test_zabun_url_encoded_in_next_image() -> None:
    """A Zabun host URL-encoded inside a Next.js image URL gives zabun."""
    html = (
        '<img src="/_next/image?url=https%3A%2F%2Fskarabeewebp.cdn.360.zabun.be'
        '%2Ffilestore%2F123.webp&amp;w=640&amp;q=75">'
    )
    assert detect_platform([html]).platform == "zabun"


def test_platform_from_decoded_host_only() -> None:
    """A host that matches only after URL-decoding, with encoded dots, gives zabun."""
    html = '<img src="/_next/image?url=https%3A%2F%2Ffiles%2Ezabun%2Ebe%2F1.jpg&amp;w=64">'
    assert not re.search(r"\.zabun\.be\b", html, re.IGNORECASE)
    assert detect_platform([html]).platform == "zabun"


def test_hosts_are_url_decoded() -> None:
    """_hosts reads every URL of src, href and srcset, also URL-encoded ones."""
    html = (
        '<a href="https://www.example.be/nl/te-koop">Te koop</a>'
        '<img src="/_next/image?url=https%3A%2F%2Fthumbs.zabun.be%2F1.jpg&amp;w=64"'
        ' srcset="//cdn.omnicasapictures.com/a.jpg 1x, https://R2.storagewhise.eu/b.jpg 2x">'
        '<a href="/relative/path">Relative</a>'
    )
    assert _hosts(html) == [
        "cdn.omnicasapictures.com",
        "r2.storagewhise.eu",
        "thumbs.zabun.be",
        "www.example.be",
    ]


@pytest.mark.parametrize(
    ("html", "platform", "supported"),
    [
        ('<img src="https://cdn.omnicasapictures.com/data.public/1898/0/1">', "omnicasa", True),
        (
            '<link rel="stylesheet" href="/wp-content/themes/realhomes/assets/main.css">',
            "realhomes",
            True,
        ),
        (
            '<link rel="alternate" type="application/json"'
            ' href="https://immo.example/wp-json/wp/v2/property/42">',
            "realhomes",
            True,
        ),
        ('<div class="rh_property__row"></div>', "realhomes", True),
        ('<img src="https://r2.storagewhise.eu/storage/pictures/1.jpg">', "whise", False),
        ('<div id="houzez_single_property_map"></div>', "houzez", False),
        ('<script id="houzez-single-property-map-js-extra"></script>', "houzez", False),
        ('<script src="/wp-content/themes/houzez/js/custom.js"></script>', "houzez", False),
    ],
)
def test_markers(html: str, platform: str, supported: bool) -> None:
    """Each marker of the rule table gives its platform and supported flag."""
    result = detect_platform([html])
    assert result.platform == platform
    assert result.supported is supported
    assert result.platform_marker is not None


def test_houzez_rest_route_is_not_realhomes() -> None:
    """The REST route ``wp/v2/properties`` is not the RealHomes type ``wp/v2/property``."""
    html = '<link rel="alternate" href="https://example.com/wp-json/wp/v2/properties/7">'
    assert detect_platform([html]).platform is None


def test_platform_on_second_page() -> None:
    """A marker only on the listing page is found."""
    assert detect_platform([WORDPRESS_PAGE, ZABUN_PAGE]).platform == "zabun"


def test_rule_table() -> None:
    """Rule ids are unique and kebab-case, and every rule has a valid regex marker."""
    ids = [rule.id for rule in PLATFORM_RULES]
    assert len(ids) == len(set(ids))
    for rule in PLATFORM_RULES:
        assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", rule.id)
        assert rule.label
        assert rule.markers
        for marker in rule.markers:
            re.compile(marker)


def test_platform_label() -> None:
    """platform_label gives the label of a known id and the id of an unknown one."""
    assert platform_label("zabun") == "Zabun / SkarabeeCMS"
    assert platform_label("gone") == "gone"
    assert platform_label(None) is None
