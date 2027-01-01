"""Website URL identity: when two discovered URLs are the same website.

One website is one scraping candidate.  Discovery sources give each branch of an
agency its own link to the agency website, with its own path, subdomain or
tracking parameters, so the same website arrives under many URLs.  Two values
are kept per website:

- the *address* (:func:`website_url`): the home page of the discovered host,
  e.g. ``https://www.redpiso.es/`` for the branch page
  ``https://www.redpiso.es/oficina/madrid-retiro``.  The auditor fetches it
  as the home page, so the scheme and host stay as discovered: the scheme and
  ``www.`` decide whether the site answers, and the SSL check reads the
  scheme.  Of the places of a website, one on the registrable domain itself
  (:func:`is_home_host`) gives the address rather than a branch subdomain.
- the *key* (:func:`website_key`): the identity used to match websites. It is
  the registrable domain (eTLD+1) of the host by the Public Suffix List,
  private section included: ``madrid68.tecnocasa.es/x`` and
  ``www.tecnocasa.es`` are both ``tecnocasa.es``, while ``foo.wixsite.com``
  stays ``foo.wixsite.com`` because ``wixsite.com`` is a public suffix.
  An internationalized domain name counts in its ASCII form by UTS #46, label
  by label: ``bücher.de`` and ``xn--bcher-kva.de`` are both
  ``xn--bcher-kva.de``; the dashboard shows an override domain in Unicode
  (:func:`display_domain`).

The path, the query and the subdomain no longer count: a chain publishes its
branches as paths (``redpiso.es/oficina/...``) or subdomains
(``madrid68.tecnocasa.es``) of one website, and keying them apart made one
scraping candidate out of every branch.  International groups mostly use one
domain per country (``jll.es``), which stays separate.  The exceptions are rows
of the table ``website_identity_overrides`` (:class:`IdentityRules`,
:func:`load_identity_rules`), edited on the dashboard:

- ``excluded_domains``: portals and social networks, never an agency website
  (:func:`is_excluded`);
- ``split_by_subdomain``: hosting platforms missing from the Public Suffix
  List, where each subdomain is a separate website;
- ``split_by_country``: groups whose country entities share one domain; the
  key is the domain and the country of the place, e.g. ``engelvoelkers.com|ES``.

The functions that depend on the overrides take them as *rules*.

The Public Suffix List is the snapshot bundled with ``tldextract``, so computing
a key needs no network access.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit, urlunsplit

import idna
import tldextract

if TYPE_CHECKING:
    import asyncpg

#: Query parameters that track the visitor and do not change the page.
#: Compared lowercase; any name starting with ``utm_`` is also a tracker.
TRACKING_PARAMETERS = frozenset(
    {
        "gclid",
        "gbraid",
        "wbraid",
        "dclid",
        "fbclid",
        "msclkid",
        "yclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "_ga",
        "_gl",
    }
)


def _is_tracking(segment: str) -> bool:
    name = segment.split("=", 1)[0].lower()
    return name.startswith("utm_") or name in TRACKING_PARAMETERS


def _kept_segments(query: str) -> list[str]:
    return [s for s in query.split("&") if s and not _is_tracking(s)]


def clean_website_url(url: str) -> str:
    """Return *url* without tracking parameters and fragment, otherwise unchanged."""
    parts = urlsplit(url.strip())
    query = "&".join(_kept_segments(parts.query))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def website_url(url: str, *, rules: IdentityRules) -> str:
    """Return the address of the website of a place at *url*: the home page of its host.

    The scheme and host (with ``www.`` and port) stay as discovered; the path
    becomes ``/`` (an empty one stays empty) and the query and fragment go,
    since a place URL is often a branch page.  A URL without a scheme is read
    as a host and a path, as :func:`website_key` reads it, and stays without
    one: ``www.redpiso.es/oficina/madrid-retiro`` gives ``www.redpiso.es/``.
    As :func:`clean_website_url` returns them, without tracking parameters,
    stay: a URL on a ``split_by_country`` domain (its path is the country
    entity, e.g. ``engelvoelkers.com/es/madrid``) and a URL without a host.
    """
    cleaned = clean_website_url(url)
    domain = registrable_domain(url)
    if not domain or domain in rules.split_by_country:
        return cleaned
    schemeless = not _has_scheme(cleaned)
    parts = _split(cleaned)
    home = "/" if parts.path else ""
    if schemeless:
        return parts.netloc + home
    return urlunsplit((parts.scheme, parts.netloc, home, "", ""))


def is_home_host(url: str) -> bool:
    """Return whether the host of *url* is its registrable domain, with or without ``www.``.

    ``https://www.tecnocasa.es/x`` is on the home host, ``https://madrid68.tecnocasa.es/``
    on a branch subdomain.
    """
    host = _host(url)
    return bool(host) and host == registrable_domain(url)


OVERRIDE_RULES = ("excluded_domains", "split_by_subdomain", "split_by_country")
"""The values of ``website_identity_overrides.rule``, as its CHECK constraint allows them."""


@dataclass(frozen=True)
class IdentityRules:
    """The website identity overrides, registrable domains in lowercase ASCII form (:func:`_host`).

    The field names are the values of :data:`OVERRIDE_RULES`.
    """

    excluded_domains: frozenset[str] = frozenset()
    split_by_subdomain: frozenset[str] = frozenset()
    split_by_country: frozenset[str] = frozenset()


NO_OVERRIDES = IdentityRules()
"""No override: every website is its registrable domain."""


async def load_identity_rules(conn: asyncpg.Connection) -> IdentityRules:
    """Read the identity overrides stored in ``website_identity_overrides``."""
    rows = await conn.fetch("SELECT rule, domain FROM website_identity_overrides")
    lists: dict[str, set[str]] = {rule: set() for rule in OVERRIDE_RULES}
    for row in rows:
        lists[row["rule"]].add(row["domain"])
    return IdentityRules(**{rule: frozenset(domains) for rule, domains in lists.items()})


@cache
def _extractor() -> tldextract.TLDExtract:
    # The bundled snapshot only: no download, no cache directory.
    return tldextract.TLDExtract(
        suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True
    )


# A scheme (RFC 3986) and an authority, or a network-path reference, at the
# start of the URL: a "://" further on, in a path or query, is no scheme.
_SCHEME = re.compile(r"^(?:[a-z][a-z0-9+.-]*:)?//", re.IGNORECASE)


def _has_scheme(url: str) -> bool:
    return _SCHEME.match(url) is not None


def _split(url: str) -> SplitResult:
    """Split *url*, reading a URL without a scheme, such as ``example.com/x``, as host and path."""
    url = url.strip()
    return urlsplit(url if _has_scheme(url) else "//" + url)


def _host(url: str) -> str:
    """The lowercase ASCII host of *url* without port, trailing dot and ``www.``.

    A URL without a scheme, such as ``example.com/x``, is read as a host and a path.
    An internationalized domain name is converted to its ASCII form by UTS #46
    with the IDNA2008 checks of ``idna``: ``bücher.de`` and ``xn--bcher-kva.de``
    are one host, so one key.  When ``idna`` refuses a label, the other labels
    are still converted (:func:`_ascii_host`): an ASCII label, such as
    ``ex_ample`` (an underscore occurs in practice), stays as it is, lowercase,
    and a non-ASCII one, such as ``ex_ämple``, is mapped and punycoded as the
    WHATWG URL Standard does (:func:`_ascii_label`).  Only a label with a code
    point that UTS #46 disallows stays Unicode.
    """
    host = _ascii_host(_split(url).hostname or "").rstrip(".")
    return host.removeprefix("www.")


def _ascii_host(host: str) -> str:
    """The ASCII form of the lowercase *host* by UTS #46, label by label when it is refused.

    When ``idna`` refuses the host, each label is converted on its own
    (:func:`_ascii_label`): ``ex_ample.bücher.de`` gives
    ``ex_ample.xn--bcher-kva.de``, so its registrable domain is the one of
    ``bücher.de``.  An ASCII host is returned at once: UTS #46 leaves it
    unchanged or refuses it.
    """
    if host.isascii():
        return host
    try:
        return idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError:
        return ".".join(_ascii_label(label) for label in _LABEL_SEPARATORS.split(host))


# The label separators of UTS #46: the full stop and its ideographic, full-width
# and half-width forms.
_LABEL_SEPARATORS = re.compile("[.\u3002\uff0e\uff61]")


def _ascii_label(label: str) -> str:
    """The ASCII form of one *label* by UTS #46.

    A label that ``idna`` refuses, by its IDNA2008 checks, is mapped by UTS #46
    and punycoded, as the WHATWG URL Standard does, so that it gives the same
    key as its ``xn--`` spelling: ``i❤`` gives ``xn--i-7iq`` and ``ex_ämple``
    gives ``xn--ex_mple-7wa``.  Only a label with a code point that UTS #46
    disallows, such as U+2488, has no ASCII form and stays as it is.
    """
    if label.isascii():
        return label
    try:
        return idna.encode(label, uts46=True).decode("ascii")
    except idna.IDNAError:
        pass
    try:
        # UseSTD3ASCIIRules is false in the WHATWG URL Standard, and the
        # separators are split off already: no mapping gives another full stop.
        mapped = idna.uts46_remap(label, std3_rules=False)
    except idna.IDNAError:
        return label
    if mapped.isascii():
        return mapped
    return "xn--" + mapped.encode("punycode").decode("ascii")


def display_domain(domain: str) -> str:
    """The Unicode form of the ASCII *domain* for display, e.g. ``bücher.de`` for
    ``xn--bcher-kva.de``; *domain* unchanged when it is no valid IDN, such as ``ex_ample.com``.
    """
    try:
        return idna.decode(domain)
    except idna.IDNAError:
        return domain


def registrable_domain(url: str) -> str:
    """Return the registrable domain (eTLD+1) of the host of *url*.

    A host without one, such as an IP address or ``localhost``, is returned as
    it is; an empty string means *url* has no host.
    """
    host = _host(url)
    return _extractor()(host).top_domain_under_public_suffix or host


# Labels of letters, digits and hyphens, at least two: no space, quote or slash.
# The domain is the ASCII form of an IDN (:func:`_host`), except a label with a
# code point that UTS #46 disallows.
_DOMAIN = re.compile(r"[\w-]+(?:\.[\w-]+)+")


def override_domain(url: str) -> str:
    """Return the registrable domain of *url* as an identity override stores it.

    The domain is in ASCII form, as the keys are: ``bücher.de`` and
    ``ex_ample.bücher.de`` give ``xn--bcher-kva.de``; only a label with a code
    point that UTS #46 disallows stays Unicode.  Unlike :func:`registrable_domain`, a host without a
    registrable domain is refused: an override on it would match no place.
    Examples: a domain without its TLD (``sothebysrealty``), a public suffix
    itself (``wixsite.com``) or an IP address.

    Raises:
        ValueError: *url* has no host, or its host has no registrable domain.
    """
    host = _host(url)
    if not host:
        raise ValueError(f"not a domain: {url!r}")
    domain: str = _extractor()(host).top_domain_under_public_suffix
    if not domain or not _DOMAIN.fullmatch(domain):
        raise ValueError(f"not a registrable domain: {url!r}")
    return domain


def website_key(url: str, country: str | None = None, *, rules: IdentityRules) -> str:
    """Return the identity of the website at *url*, for a place in *country*, by *rules*.

    Examples: ``https://madrid68.tecnocasa.es/x`` gives ``tecnocasa.es``;
    ``https://foo.webnode.es`` gives ``foo.webnode.es`` (``webnode.es`` in
    ``split_by_subdomain``);
    ``https://www.engelvoelkers.com/es/madrid`` in country ``ES`` gives
    ``engelvoelkers.com|ES`` (in ``split_by_country``; without a country, the
    domain alone).  A URL without a host is its own key, as
    :func:`clean_website_url` returns it.
    """
    domain = registrable_domain(url)
    if not domain:
        return clean_website_url(url)
    if domain in rules.split_by_subdomain:
        return _host(url)
    if domain in rules.split_by_country and country:
        return f"{domain}|{country.upper()}"
    return domain


def is_excluded(url: str, *, rules: IdentityRules) -> bool:
    """Return whether *url* is on a domain that is never an agency website (a portal) by *rules*."""
    return registrable_domain(url) in rules.excluded_domains
