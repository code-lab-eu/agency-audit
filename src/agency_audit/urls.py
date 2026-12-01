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

The path, the query and the subdomain no longer count: a chain publishes its
branches as paths (``redpiso.es/oficina/...``) or subdomains
(``madrid68.tecnocasa.es``) of one website, and keying them apart made one
scraping candidate out of every branch.  International groups mostly use one
domain per country (``jll.es``), which stays separate.  The exceptions live in
``website_identity.yaml`` (:func:`identity_rules`):

- ``excluded_domains``: portals and social networks, never an agency website
  (:func:`is_excluded`);
- ``split_by_subdomain``: hosting platforms missing from the Public Suffix
  List, where each subdomain is a separate website;
- ``split_by_country``: groups whose country entities share one domain; the
  key is the domain and the country of the place, e.g. ``engelvoelkers.com|ES``.

The placeholder URL of a place without a website (on ``google.com``, e.g.
``https://maps.google.com/?cid=...``) keeps the path key (:func:`path_key`),
host + path + kept query, since every such place is a different agency.

The Public Suffix List is the snapshot bundled with ``tldextract``, so computing
a key needs no network access.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import tldextract
import yaml

IDENTITY_RULES_PATH = Path(__file__).parent / "website_identity.yaml"

#: Registrable domains of the placeholder URLs stored for places without a website.
PLACEHOLDER_DOMAINS = frozenset({"google.com"})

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

_DEFAULT_PORTS = {"http": 80, "https": 443}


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


def website_url(url: str) -> str:
    """Return the address of the website of a place at *url*: the home page of its host.

    The scheme and host (with ``www.`` and port) stay as discovered; the path
    becomes ``/`` (an empty one stays empty) and the query and fragment go,
    since a place URL is often a branch page.  As
    :func:`clean_website_url` returns them, without tracking parameters, stay:
    a placeholder URL (its query names the place), a URL on a
    ``split_by_country`` domain (its path is the country entity, e.g.
    ``engelvoelkers.com/es/madrid``) and a URL without a host.
    """
    cleaned = clean_website_url(url)
    parts = urlsplit(cleaned)
    domain = registrable_domain(url)
    if (
        not parts.netloc
        or not domain
        or domain in PLACEHOLDER_DOMAINS
        or domain in identity_rules().split_by_country
    ):
        return cleaned
    return urlunsplit((parts.scheme, parts.netloc, "/" if parts.path else "", "", ""))


def is_home_host(url: str) -> bool:
    """Return whether the host of *url* is its registrable domain, with or without ``www.``.

    ``https://www.tecnocasa.es/x`` is on the home host, ``https://madrid68.tecnocasa.es/``
    on a branch subdomain.
    """
    host = _host(url)
    return bool(host) and host == registrable_domain(url)


def path_key(url: str) -> str:
    """Return host + path + kept query of *url*: the website key before the registrable domain.

    It ignores the scheme, ``www.``, a default port, a trailing slash, the
    fragment and the order of the query parameters, and compares query segments
    raw (never decoded or re-encoded), as migration
    ``007_add_website_url_key.sql`` does in SQL.  :func:`website_key` keeps it
    for placeholder URLs, e.g. ``maps.google.com?cid=123``.
    """
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parts.port
    except ValueError:  # non-numeric or out-of-range port: keep it as written
        port = None
        host = parts.netloc.rsplit("@", 1)[-1].lower().removeprefix("www.")
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme.lower()):
        host = f"{host}:{port}"
    path = parts.path.rstrip("/")
    segments = sorted(_kept_segments(parts.query))
    query = "?" + "&".join(segments) if segments else ""
    return f"{host}{path}{query}"


@dataclass(frozen=True)
class IdentityRules:
    """The overrides of ``website_identity.yaml``, registrable domains in lowercase."""

    excluded_domains: frozenset[str] = frozenset()
    split_by_subdomain: frozenset[str] = frozenset()
    split_by_country: frozenset[str] = frozenset()


def load_identity_rules(path: Path = IDENTITY_RULES_PATH) -> IdentityRules:
    """Read the identity overrides from *path*; a missing list is empty."""
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    def domains(name: str) -> frozenset[str]:
        return frozenset(str(d).strip().lower() for d in data.get(name) or ())

    return IdentityRules(
        excluded_domains=domains("excluded_domains"),
        split_by_subdomain=domains("split_by_subdomain"),
        split_by_country=domains("split_by_country"),
    )


@cache
def identity_rules() -> IdentityRules:
    """The identity overrides shipped with the package, read once."""
    return load_identity_rules()


@cache
def _extractor() -> tldextract.TLDExtract:
    # The bundled snapshot only: no download, no cache directory.
    return tldextract.TLDExtract(
        suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True
    )


def _host(url: str) -> str:
    """The lowercase host of *url* without port, trailing dot and ``www.``.

    A URL without a scheme, such as ``example.com/x``, is read as a host and a path.
    """
    url = url.strip()
    if "://" not in url and not url.startswith("//"):
        url = "//" + url
    host = (urlsplit(url).hostname or "").rstrip(".")
    return host.removeprefix("www.")


def registrable_domain(url: str) -> str:
    """Return the registrable domain (eTLD+1) of the host of *url*.

    A host without one, such as an IP address or ``localhost``, is returned as
    it is; an empty string means *url* has no host.
    """
    host = _host(url)
    return _extractor()(host).top_domain_under_public_suffix or host


def website_key(url: str, country: str | None = None) -> str:
    """Return the identity of the website at *url*, for a place in *country*.

    Examples: ``https://madrid68.tecnocasa.es/x`` gives ``tecnocasa.es``;
    ``https://foo.webnode.es`` gives ``foo.webnode.es`` (``split_by_subdomain``);
    ``https://www.engelvoelkers.com/es/madrid`` in country ``ES`` gives
    ``engelvoelkers.com|ES`` (``split_by_country``; without a country, the
    domain alone).
    """
    domain = registrable_domain(url)
    if not domain or domain in PLACEHOLDER_DOMAINS:
        return path_key(url)
    rules = identity_rules()
    if domain in rules.split_by_subdomain:
        return _host(url)
    if domain in rules.split_by_country and country:
        return f"{domain}|{country.upper()}"
    return domain


def is_excluded(url: str) -> bool:
    """Return whether *url* is on a domain that is never an agency website (a portal)."""
    return registrable_domain(url) in identity_rules().excluded_domains


def is_maps_only_url(url: str) -> bool:
    """Return whether *url* is the placeholder stored for a place without a website."""
    parts = urlsplit(url)
    return (parts.hostname or "").lower() == "maps.google.com" and parts.query.startswith("cid=")
