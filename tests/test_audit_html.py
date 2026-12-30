"""Tests of the HTML parsing that the audit checks share."""

from __future__ import annotations

import pytest

from agency_audit.audit.html import parse_html
from agency_audit.audit.property_count import _find_listing_page_url


@pytest.mark.parametrize(
    "start_tag",
    [
        "<template>",
        '<template slot="links" slot-scope="props">',
        '<template x-if="count > 0">',
        "<template x-if='count > 0'>",
        "<TEMPLATE\n  v-slot:links>",
    ],
)
def test_template_content_is_in_the_tree(start_tag):
    """The content of a template is found, without a rest of its tags as text."""
    tree = parse_html(f"<body>{start_tag}<a href='/x'>Link</a></template></body>")
    assert [link.attributes["href"] for link in tree.css("a")] == ["/x"]
    assert tree.body.text() == "Link"


def test_nested_templates_are_in_the_tree():
    tree = parse_html("<template><p>1</p><template><p>2</p></template></template>")
    assert [p.text() for p in tree.css("p")] == ["1", "2"]


def test_element_with_a_longer_name_is_kept():
    """A custom element whose name starts with "template" is no template."""
    tree = parse_html("<template-list><a href='/x'>Link</a></template-list>")
    assert tree.css_first("template-list > a") is not None


def test_listing_page_linked_in_a_template_is_found():
    """The navigation of a Vue website is in a template of the served page."""
    html = '<my-menu><template v-slot:links><a href="/properties">Buy</a></template></my-menu>'
    assert _find_listing_page_url("https://example.com", html) == "https://example.com/properties"
