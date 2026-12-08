"""Encoded sitemap dispatch must retain all existing evidence boundaries."""
from types import SimpleNamespace

import pytest

from app.services.scraper import ai_repair_live as live
from app.services.scraper.official_catalogue_repair import discover_official_catalogue


HOME = "https://university.example"
SITEMAP = HOME + "/sitemap.xml"
ONE = HOME + "/courses/accounting-and-finance-ba-hons"
TWO = HOME + "/courses/business-and-finance-ba-hons"


def sitemap(root="urlset", prolog=True):
    item = "url" if root == "urlset" else "sitemap"
    declaration = '<?xml version="1.0" encoding="utf-8"?>' if prolog else ""
    return (
        "\ufeff" + declaration
        + f'<{root} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<{item}><loc>{url}</loc></{item}>" for url in (ONE, TWO))
        + f"</{root}>"
    )


@pytest.mark.parametrize("root,classification", [
    ("urlset", "sitemap"), ("sitemapindex", "sitemap_index"),
])
@pytest.mark.parametrize("prolog", [True, False])
def test_bom_sitemap_dispatches_to_bounded_xml_validator(root, classification, prolog):
    result = live.inspect_page(SITEMAP, sitemap(root, prolog))
    assert result["classification"] == classification
    assert result["links"] == [{"url": ONE}, {"url": TWO}]
    assert result["candidateOnly"] is True
    assert result["coverageComplete"] is True
    assert "owned_html" not in result


def test_bom_sniffing_does_not_rewrite_source_or_change_byte_budget(monkeypatch):
    from app.services.scraper import repair_sitemap_evidence
    original = sitemap()
    received = []
    inspect = repair_sitemap_evidence.inspect_sitemap

    def capture(url, xml, **limits):
        received.append((url, xml, limits))
        return inspect(url, xml, **limits)

    monkeypatch.setattr(repair_sitemap_evidence, "inspect_sitemap", capture)
    live.inspect_page(SITEMAP, original)
    assert received == [(SITEMAP, original, {
        "byte_limit": live._MAX_SITEMAP_BYTES,
        "link_limit": live._MAX_SITEMAP_LOCATIONS,
    })]


@pytest.mark.parametrize("xml", [
    '\ufeff<?xml version="1.0"?><urlset><url><loc>unfinished',
    '\ufeff<?xml version="1.0"?><urlset><url><loc>bad</url></loc></urlset>',
    '\ufeff<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY x SYSTEM '
    '"file:///etc/passwd">]><urlset><url><loc>&x;</loc></url></urlset>',
])
def test_bom_does_not_authorize_malformed_or_entity_sitemaps(xml):
    result = live.inspect_page(SITEMAP, xml)
    assert result["classification"] == "unconfirmed"
    assert result["coverageComplete"] is False
    assert result["links"] == []


def test_bom_does_not_turn_html_or_navigation_into_course_evidence():
    html = '\ufeff<html><body><nav>Degree Duration IELTS 6.5</nav><p>Visit us</p></body></html>'
    assert live.inspect_page(HOME, html)["classification"] != "course"


def test_bom_sitemap_keeps_partial_prefix_incomplete(monkeypatch):
    xml = sitemap().removesuffix("</urlset>") + "<url><loc>" + "x" * 1000
    monkeypatch.setattr(live, "_MAX_SITEMAP_BYTES", 500)
    result = live.inspect_page(SITEMAP, xml)
    assert result["classification"] == "sitemap"
    assert result["coverageComplete"] is False
    assert result["candidateOnly"] is True
    assert result["links"] == [{"url": ONE}, {"url": TWO}]


@pytest.mark.asyncio
async def test_bom_catalogue_acquisition_and_fresh_replay_are_identical():
    from app.services.scraper.config.schema import UniConfig
    cfg = UniConfig(slug="test", name="Test", base_url=HOME, scrape_url=HOME)
    visited = []

    async def fetch(url):
        visited.append(url)
        if url == SITEMAP:
            return live.inspect_page(url, sitemap(), cfg)
        return {"url": url, "classification": "unconfirmed", "links": []}

    evidence = SimpleNamespace(ctx={"scrape_url": HOME, "catalogue_recovery": True},
        config=cfg, extra_hosts=(), fetch=fetch, fetch_seconds=20, max_pages=12)
    found = await discover_official_catalogue(evidence)
    assert SITEMAP in visited
    assert found["source"] is not None
    assert set(found["candidates"]) == {ONE, TWO}
    fresh = await fetch(SITEMAP)
    assert fresh == live.inspect_page(SITEMAP, sitemap(), cfg)
    # An XML location is still only a candidate; no live course is confirmed.
    assert fresh["candidateOnly"] is True
    assert fresh["classification"] != "course"


@pytest.mark.asyncio
async def test_rejected_hosts_do_not_consume_catalogue_navigation_slots():
    from app.services.scraper.config.schema import UniConfig
    catalogue = HOME + "/study/find-a-course/a-z-of-courses.aspx"
    obsolete = "https://obsolete.example/sitemap.xml"
    cfg = UniConfig(slug="test", name="Test", base_url=HOME, scrape_url=HOME)
    cfg.discovery.sitemap_url = obsolete
    visited = []
    # The sitemap really is published XML, but all its locations still use
    # the old domain. It must not authorize that host or those locations.
    legacy_xml = sitemap().replace(HOME, "https://obsolete.example")
    home_html = f'<main><h1>Find your place</h1><a href="{catalogue}">A-Z of courses</a></main>'
    catalogue_html = (
        '<main><h1>A-Z of courses</h1>'
        f'<a href="{ONE}">Accounting and Finance BA (Hons)</a>'
        f'<a href="{TWO}">Business and Finance BA (Hons)</a></main>'
    )

    async def fetch(url):
        visited.append(url)
        return live.inspect_page(url, {
            SITEMAP: legacy_xml, HOME: home_html, catalogue: catalogue_html,
        }[url], cfg)

    evidence = SimpleNamespace(ctx={"scrape_url": HOME, "catalogue_recovery": True},
        config=cfg, extra_hosts=(), fetch=fetch, fetch_seconds=20, max_pages=12)
    result = await discover_official_catalogue(evidence)
    assert visited == [SITEMAP, HOME, catalogue]
    assert obsolete not in visited
    assert result["source"] == catalogue
    assert set(result["candidates"]) == {ONE, TWO}


@pytest.mark.asyncio
async def test_unreadable_sources_still_consume_the_three_source_budget():
    from app.services.scraper.config.schema import UniConfig
    cfg = UniConfig(slug="test", name="Test", base_url=HOME, scrape_url=HOME)
    cfg.discovery.seed_urls = [HOME + "/first", HOME + "/second", HOME + "/third"]
    visited = []

    async def fetch(url):
        visited.append(url)
        # More university-owned navigation must not permit an unbounded crawl.
        return {"url": url, "classification": "challenge", "links": [],
                "_source_html": '<a href="/courses">Course search</a>',
                "reason": "HTTP 403"}

    evidence = SimpleNamespace(ctx={"scrape_url": HOME, "catalogue_recovery": True},
        config=cfg, extra_hosts=(), fetch=fetch, fetch_seconds=20, max_pages=12)
    result = await discover_official_catalogue(evidence)
    assert visited == cfg.discovery.seed_urls
    assert result["source"] is None
    assert result["candidates"] == []
