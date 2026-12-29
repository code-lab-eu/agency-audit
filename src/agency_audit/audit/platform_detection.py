"""Real estate platform detection.

Recognises the real estate platform a website is built on, such as Zabun, from
the HTML of its homepage and of its listing page. A platform is a product that
many agencies share, so the scraper can share code across their sites: adding
another agency on a platform with shared scraper code is cheap.

``PLATFORM_RULES`` is the table of known platforms. Each ``PlatformRule`` has
markers: regexes, matched case-insensitively against the whole HTML of a page
and against each host named in its ``src``, ``href`` and ``srcset`` attributes
after URL-decoding them, so that a host URL-encoded in a Next.js image URL
(``/_next/image?url=https%3A%2F%2Ffiles.zabun.be%2F...``) matches too. The table
is data: a new platform is a new record.

The markers come from the spiders of ``code-lab-eu/real_estate_scraper``. Each
was confirmed with one request to a page of an example site in December 2026:

- ``zabun``: ``*.zabun.be`` on the homepage of immolietaer.be
- ``omnicasa``: ``cdn.omnicasapictures.com`` on the homepage of biv.eu
- ``realhomes``: the theme path on the homepage of immomouscron.be, the REST
  type and the ``rh_property__`` class prefix on one of its property pages
- ``whise``: ``r2.storagewhise.eu`` on the homepage of immolierman.be
- ``houzez``: the theme path on the homepage of imotitomov.com, the map markers
  on one of its property pages

Markers that this check did not confirm are left out: the ``rh_page__`` class
prefix of RealHomes, and the Whise hosts ``whisestorageprod.blob.core.windows.net``
and ``api.whise.eu``. Apimo is left out: its only marker is a generic CloudFront
host.

The first rule in table order with a matching marker wins.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote

from agency_audit.audit.html import parse_html
from agency_audit.audit.models import PlatformResult


@dataclass(frozen=True)
class PlatformRule:
    """A real estate platform and the markers that identify it.

    Attributes:
        id: Kebab-case id, stored in ``audit_data`` as ``platform``.
        label: Name shown to people.
        supported: True when the scraper has code shared across the sites of
            the platform.
        markers: Regexes matched against the HTML and the hosts of a page.
    """

    id: str
    label: str
    supported: bool
    markers: tuple[str, ...]


PLATFORM_RULES: tuple[PlatformRule, ...] = (
    PlatformRule(
        id="zabun",
        label="Zabun / SkarabeeCMS",
        supported=True,
        markers=(r"\.zabun\.be\b",),
    ),
    PlatformRule(
        id="omnicasa",
        label="Omnicasa",
        supported=True,
        markers=(r"cdn\.omnicasapictures\.com",),
    ),
    PlatformRule(
        id="realhomes",
        label="RealHomes (WordPress theme)",
        supported=True,
        markers=(
            r"/wp-json/wp/v2/property(?![\w-])",
            r"wp-content/themes/realhomes",
            r"\brh_property__",
        ),
    ),
    PlatformRule(
        id="whise",
        label="Whise",
        supported=False,
        markers=(r"r2\.storagewhise\.eu",),
    ),
    PlatformRule(
        id="houzez",
        label="Houzez (WordPress theme)",
        supported=False,
        markers=(
            r"houzez_single_property_map",
            r"houzez-single-property-map-js-extra",
            r"wp-content/themes/houzez",
        ),
    ),
)

_COMPILED_RULES: tuple[tuple[PlatformRule, tuple[tuple[str, re.Pattern[str]], ...]], ...] = tuple(
    (rule, tuple((marker, re.compile(marker, re.IGNORECASE)) for marker in rule.markers))
    for rule in PLATFORM_RULES
)

_URL_ATTRIBUTES = ("src", "href", "srcset")
_HOST_RE = re.compile(r"(?:https?:)?//([a-z0-9.-]+)", re.IGNORECASE)


def platform_label(platform_id: str | None) -> str | None:
    """Return the label of the platform with ``platform_id``, or the id itself when unknown."""
    if platform_id is None:
        return None
    for rule in PLATFORM_RULES:
        if rule.id == platform_id:
            return rule.label
    return platform_id


def _hosts(html_text: str) -> list[str]:
    """Return the hosts named in the URL-decoded src, href and srcset attributes."""
    tree = parse_html(html_text)
    hosts: set[str] = set()
    for element in tree.css(", ".join(f"[{name}]" for name in _URL_ATTRIBUTES)):
        for name in _URL_ATTRIBUTES:
            value = element.attributes.get(name)
            if value:
                hosts.update(host.lower() for host in _HOST_RE.findall(unquote(value)))
    return sorted(hosts)


def detect_platform(pages: list[str]) -> PlatformResult:
    """Detect the real estate platform from the HTML of a website's pages.

    Args:
        pages: HTML of the pages to check, such as the homepage and the listing
            page.

    Returns:
        The platform of the first rule with a matching marker, with its
        ``supported`` flag and the marker; all fields None when no rule matches.
    """
    haystacks = [text for html_text in pages for text in (html_text, *_hosts(html_text))]
    for rule, markers in _COMPILED_RULES:
        for marker, pattern in markers:
            if any(pattern.search(text) for text in haystacks):
                return PlatformResult(
                    platform=rule.id, supported=rule.supported, platform_marker=marker
                )
    return PlatformResult()
