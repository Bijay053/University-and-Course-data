"""Abertay: discovery must seed the full Funnelback /course-search catalogue.

Without seeds, BFS found ~10 of 56 undergraduate degrees (52 raw candidates).
"""
import hashlib
import re
import shutil
from pathlib import Path

from app.services.scraper.config import loader
from app.services.scraper.config.loader import load_uni_config
from app.services.scraper.discovery import _unwrap_funnelback_redirect

UNIS = Path(__file__).resolve().parents[1] / "scraper_config" / "unis"


def _cfg():
    return load_uni_config(
        slug="abertay", name="Abertay University",
        scrape_url="https://www.abertay.ac.uk", university_id=117,
        create_missing_stub=False,
    )


def test_seeds_cover_every_course_search_page():
    d = _cfg().discovery
    pages = {int(m.group(1)) for u in d.seed_urls
             if (m := re.search(r"/course-search\?pageNumber=(\d+)$", u))}
    assert set(range(1, 15)) <= pages
    assert d.seed_urls[0].endswith("pageNumber=1")
    assert d.skip_sitemap_fallback is True


def test_course_patterns_keep_degrees_and_drop_preparation_and_hubs():
    d = _cfg().discovery
    detail = [re.compile(p) for p in d.course_detail_url_patterns]
    block = [re.compile(p) for p in d.block_url_patterns]

    def kept(u):
        return any(p.search(u) for p in detail) and not any(p.search(u) for p in block)

    for u in (
        "https://www.abertay.ac.uk/course-search/undergraduate/accounting-and-finance/",
        "https://www.abertay.ac.uk/course-search/postgraduate-taught/global-mba/",
        "https://www.abertay.ac.uk/course-search/postgraduate-research/accounting-and-finance/",
        "https://www.abertay.ac.uk/course-search/online-masters-degrees/msc-cybersecurity/",
    ):
        assert kept(u), u
    for u in (
        "https://www.abertay.ac.uk/course-search/preparation-courses/ahead/",
        "https://www.abertay.ac.uk/courses/postgraduate-taught/",
        "https://www.abertay.ac.uk/courses/undergraduate/request-prospectus/",
        "https://www.abertay.ac.uk/course-search?pageNumber=3",
    ):
        assert not kept(u), u


def test_funnelback_card_links_unwrap_to_course_pages():
    href = ("https://search.abertay.ac.uk/s/redirect?collection=abertay~sp-umbraco-courses"
            "&url=https%3A%2F%2Fwww.abertay.ac.uk%2Fcourse-search%2Fundergraduate%2Faccounting-and-finance%2F"
            "&auth=x&profile=umbraco-courses&rank=4&query=%21null?return=")
    assert _unwrap_funnelback_redirect(href) == (
        "https://www.abertay.ac.uk/course-search/undergraduate/accounting-and-finance/")


def test_verified_recipe_wins_over_production_generated_stub(tmp_path):
    shutil.copy(UNIS / "abertay.yaml", tmp_path / "abertay.yaml")
    body = (
        "# Abertay University\n# Hostname: www.abertay.ac.uk\n"
        "# Country: United Kingdom  |  Currency: GBP\n# Slug: abertay\n"
        "# Auto-generated: 2026-11-10\n#\n"
        "# This stub was created automatically on the first scrape of this university.\n"
        "# Review and expand it to improve discovery and extraction quality.\n"
        "# See scraper_config/defaults.yaml for all available options.\n\n"
        "discovery: {}\n\nextraction:\n  fees:\n    default_currency: GBP\n"
    )
    digest = hashlib.sha256(body.encode()).hexdigest()
    (tmp_path / "abertay_117.yaml").write_text(
        f"{loader._GENERATED_STUB_DIGEST_PREFIX}{digest}\n{body}")
    path, _ = loader._select_uni_yaml(
        slug="abertay", university_id=117,
        scrape_url="https://www.abertay.ac.uk", unis_dir=tmp_path)
    assert path.name == "abertay.yaml"


def test_exact_course_pages_skip_name_only_qualifier_rejection():
    assert _cfg().extraction.staging.skip_degree_qualifier_check is True


def test_study_mode_keyword_rule_suppressed_and_online_section_authoritative():
    import re
    cfg = _cfg()
    assert cfg.extraction.study_mode.suppress_nav_rule is True
    overrides = cfg.extraction.text_cleaning.field_overrides
    assert [(o.field, o.value) for o in overrides] == [("study_mode", "Online")]
    rx = overrides[0].url_regex
    assert re.search(rx, "https://www.abertay.ac.uk/course-search/online-masters-degrees/mba-with-fintech/")
    for campus in ("undergraduate/strength-and-conditioning", "postgraduate-taught/global-mba",
                   "postgraduate-research/marketing"):
        assert not re.search(rx, f"https://www.abertay.ac.uk/course-search/{campus}/")
