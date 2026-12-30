"""HTML parsing for the audit checks.

Every check parses a page with ``parse_html``, so that all of them see the same
elements.
"""

from __future__ import annotations

import re

from selectolax.lexbor import LexborHTMLParser

# A start or end tag of a <template> element. A quoted attribute value may
# contain ">", such as x-if="count > 0". The match stops at a "<" outside quotes, so
# that a page of unterminated tags takes linear time.
_TEMPLATE_TAG_RE = re.compile(
    r"""</?template(?=[\s/>])(?:"[^"]*"|'[^']*'|[^"'<>])*+>""", re.IGNORECASE
)


def parse_html(html_text: str) -> LexborHTMLParser:
    """Parse a page, with the content of its ``<template>`` elements in the tree.

    An HTML5 parser keeps the content of a ``<template>`` outside the document,
    where no CSS selector finds it. Websites built with Vue or Alpine.js have
    their navigation and listings in such elements, so their tags are removed
    before parsing and their content stays in place.
    """
    return LexborHTMLParser(_TEMPLATE_TAG_RE.sub("", html_text))
