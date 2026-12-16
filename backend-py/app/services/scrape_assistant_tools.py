"""Bounded research tools. Model text never becomes SQL, code or a data update."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import socket
import sys
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from httpcore._backends.auto import AutoBackend
from app.services.assistant_html_excerpts import SCHEMA as HTML_EXCERPTS_SCHEMA

MAX_BYTES = 2_000_000
PDF_PARSE_SECONDS = 4


def _timed_out(exc):
    from app.services.source_timeout import is_timeout_exception
    return is_timeout_exception(exc)


class SourceReadError(ValueError):
    """A safe, user-facing failure (never expose raw transport/parser errors)."""

    def __init__(self, message, *, access_issue=None, http_status=None, failure_stage=None,
                 restriction_kind=None, timed_out=False):
        super().__init__(message)
        # A time-budget stop: the source remains unchecked, not failed.
        self.timed_out = bool(timed_out)
        self.access_issue = access_issue
        self.http_status = http_status
        self.restriction_kind = restriction_kind
        self.failure_stage = failure_stage or (
            "robots" if access_issue in {"robots_unavailable", "robots_disallowed"} else
            "source_http" if http_status is not None else None
        )


async def pdf_pages(raw: bytes) -> dict:
    """Kill and reap the parser on timeout or cancellation, not just its await."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("scrape_assistant_pdf.py")),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(raw), PDF_PARSE_SECONDS)
        if process.returncode:
            raise SourceReadError("PDF parsing failed within the memory or CPU budget.")
        result = json.loads(output)
        if result.get("error"):
            raise SourceReadError(result["error"])
        return result
    except TimeoutError:
        raise SourceReadError("PDF parsing reached its time budget; this source remains unchecked.",
                              timed_out=True) from None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def inspect_pdf(raw: bytes, url: str) -> dict:
    from app.services.scraper.pdf_classifier import is_non_tuition_fee_pdf

    document = await pdf_pages(raw)
    digest = hashlib.sha256(raw).hexdigest()[:20]
    excerpts = []
    for page in document["pages"]:
        # IDs bind the immutable document bytes, page and exact excerpt.
        for excerpt in evidence_excerpts(page["text"], [], preserve_layout=True)[:4]:
            excerpts.append({
                **excerpt, "id": f"pdf-{digest}-p{page['page']}-{excerpt['id']}",
                "page": page["page"],
            })
    text = "\n\n".join(page["text"] for page in document["pages"])
    non_tuition = is_non_tuition_fee_pdf(url, document["pages"][0]["text"])
    return {
        "url": url, "title": urlsplit(url).path.rsplit("/", 1)[-1] or "Official PDF guidance",
        "sourceType": "pdf", "verified": True, "text": text[:24000], "_fullText": text,
        "facts": [], "excerpts": excerpts, "englishLinks": [], "_pages": document["pages"],
        "pageCount": document["pageCount"], "pagesRead": len(document["pages"]),
        "unreadablePages": document["unreadablePages"], "nonTuition": non_tuition,
        "note": (
            "Text-only PDF research; no fee or IELTS values assigned. "
            "Keep page/table headers, course, international/domestic audience, year and Annual/Full Course "
            "period together; missing or ambiguous scope is unverified. Never infer annual tuition from a total. "
            "General undergraduate/postgraduate guidance does not establish individual course requirements. "
            "Retain exclusions for health courses and postgraduate research; check course-specific evidence "
            "before proposing any English-score update. "
            + ("This is non-tuition guidance: its amounts cannot establish international tuition. " if non_tuition else "")
            + (f"Unreadable pages {document['unreadablePages']} remain unverified." if document["unreadablePages"] else "")
        ),
    }


def evidence_excerpts(text: str, facts: list[dict], *, preserve_layout=False) -> list[dict]:
    """Give the model immutable quote IDs instead of asking it to copy prose."""
    if not preserve_layout:
        text = " ".join(text.split())
    starts = {0}
    for fact in facts:
        value = fact.get("value")
        if isinstance(value, (float, int)):
            variants = {str(value), f"{value:g}", f"{value:,.0f}"}
            pattern = r"(?<![\w.])(?:" + "|".join(re.escape(v) for v in variants) + r")(?![\w.])"
            starts.update(max(0, match.start() - 230) for match in list(re.finditer(pattern, text))[:3])
    for cue in ("IELTS", "international", "tuition", "fees", "award", "duration", "location"):
        starts.update(max(0, match.start() - 160) for match in list(re.finditer(re.escape(cue), text, re.I))[:2])
    if preserve_layout:
        starts = {text.rfind("\n", 0, start) + 1 for start in starts}
    selected = sorted(starts)[:24]
    result = [{"id": f"q{index}", "text": text[start:start + 800]} for index, start in enumerate(selected)]
    if not preserve_layout:
        from app.services.assistant_html_excerpts import html_windows
        result = html_windows(text, result)
    return result


class PublicNetworkBackend(AutoBackend):
    """Pin each TCP connection to a checked public IP, retaining HTTP/TLS host."""

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        host = host.decode("ascii") if isinstance(host, bytes) else host
        answers = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 4,
        )
        addresses = [ipaddress.ip_address(item[4][0]) for item in answers]
        if not addresses or any(not address.is_global for address in addresses):
            raise ValueError("Source does not resolve exclusively to public addresses.")
        chosen = next((address for address in addresses if address.version == 4), addresses[0])
        return await super().connect_tcp(
            str(chosen), port, timeout=timeout,
            local_address=local_address, socket_options=socket_options,
        )


def official_url(url: str, official_home: str) -> str:
    value = urlsplit(url)
    host = (value.hostname or "").lower().removeprefix("www.")
    owner = (urlsplit(official_home).hostname or "").lower().removeprefix("www.")
    if (
        not owner or host != owner or value.scheme != "https"
        or value.username or value.password or value.port not in (None, 443)
        or len(url) > 1800
    ):
        raise ValueError("Use an HTTPS page on this university's official website.")
    return value._replace(fragment="").geturl()


_ROBOTS_CACHE: dict[str, tuple[float, object | None]] = {}
_ROBOTS_LOCKS: dict[str, asyncio.Lock] = {}
_HOST_SEMAPHORES: dict[str, asyncio.Semaphore] = {}
_ROBOTS_TTL_SECONDS = 900.0


def _host_lock(host: str) -> asyncio.Lock:
    lock = _ROBOTS_LOCKS.get(host)
    if lock is None:
        lock = asyncio.Lock()
        _ROBOTS_LOCKS[host] = lock
    return lock


def _host_semaphore(host: str) -> asyncio.Semaphore:
    sem = _HOST_SEMAPHORES.get(host)
    if sem is None:
        sem = asyncio.Semaphore(2)
        _HOST_SEMAPHORES[host] = sem
    return sem


async def _fetch_robots_with_retry(client: httpx.AsyncClient, robots_url: str, user_agent: str):
    """Fetch and parse robots.txt once per host with 429 exponential backoff."""
    import time
    from urllib.robotparser import RobotFileParser

    host = (urlsplit(robots_url).hostname or "").lower()
    now = time.monotonic()
    cached = _ROBOTS_CACHE.get(host)
    if cached is not None and (now - cached[0]) < _ROBOTS_TTL_SECONDS:
        return cached[1]

    async with _host_lock(host):
        now = time.monotonic()
        cached = _ROBOTS_CACHE.get(host)
        if cached is not None and (now - cached[0]) < _ROBOTS_TTL_SECONDS:
            return cached[1]

        last_status = 0
        last_challenge = False
        for attempt in range(3):
            async with client.stream("GET", robots_url) as rules:
                last_status = rules.status_code
                last_challenge = rules.headers.get("cf-mitigated", "").lower() == "challenge"
                if rules.status_code == 429 and attempt < 2:
                    retry_after = rules.headers.get("retry-after", "")
                    try:
                        delay = min(float(retry_after), 6.0)
                    except (TypeError, ValueError):
                        delay = float(1.5 * (2 ** attempt))
                    await asyncio.sleep(max(0.5, delay))
                    continue
                if rules.status_code in (404, 410):
                    _ROBOTS_CACHE[host] = (time.monotonic(), None)
                    return None
                if rules.status_code != 200:
                    raise SourceReadError(
                        (f"Cloudflare challenged the robots.txt request (HTTP {last_status}); "
                         "the document was not requested. Use an authorised upload or request crawler authorisation."
                         if last_challenge else
                         f"robots.txt could not be verified (HTTP {last_status}); source access stopped without bypassing protection."),
                        access_issue="robots_unavailable", http_status=last_status,
                        restriction_kind="cloudflare_challenge" if last_challenge else "robots_http_failure",
                    )
                raw_rules = bytearray()
                async for part in rules.aiter_bytes():
                    raw_rules.extend(part)
                    if len(raw_rules) > 256_000:
                        raise SourceReadError("robots.txt exceeds the safe size limit.")
                robots_text = raw_rules.decode("utf-8", errors="replace")
                if "<html" in robots_text.lower():
                    raise SourceReadError(
                        "robots.txt returned an HTML page or protection challenge; source access stopped.",
                        access_issue="robots_unavailable",
                    )
                parser = RobotFileParser()
                parser.parse(robots_text.splitlines())
                _ROBOTS_CACHE[host] = (time.monotonic(), parser)
                return parser

        raise SourceReadError(
            f"robots.txt could not be verified (HTTP {last_status}); source access stopped without bypassing protection.",
            access_issue="robots_unavailable", http_status=last_status,
            restriction_kind="robots_http_failure",
        )


async def public_request(url: str, *, method="GET", body=None, params=None, user_agent=None,
                         timeout_seconds=9) -> bytes:
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not 1 <= timeout_seconds <= 40):
        raise ValueError("Source timeout must be between 1 and 40 seconds.")
    if method not in {"GET", "POST"}:
        raise ValueError("Unsupported research method.")
    value = urlsplit(url)
    if value.scheme != "https" or value.username or value.password or value.port not in (None, 443):
        raise ValueError("Unsafe source URL.")
    host = (value.hostname or "").lower()
    ua = user_agent or "StudyInfoCentre-SourceVerifier/1.0"
    transport = httpx.AsyncHTTPTransport(retries=0)
    transport._pool._network_backend = PublicNetworkBackend()
    async with _host_semaphore(host):
        async with httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(timeout_seconds, connect=min(4, timeout_seconds)),
            headers={"User-Agent": ua},
        ) as client:
            if method == "GET" and value.path != "/robots.txt":
                robots_url = value._replace(path="/robots.txt", query="", fragment="").geturl()
                parser = await _fetch_robots_with_retry(client, robots_url, ua)
                if parser is not None and not parser.can_fetch(ua, url):
                    raise SourceReadError(
                        "robots.txt disallows this source; no browser or proxy bypass was attempted.",
                        access_issue="robots_disallowed",
                    )
            from app.services.source_retrieval import read_permitted_source
            for attempt in range(3):
                try:
                    return await read_permitted_source(
                        client, url, method=method, body=body, params=params,
                        robots_allowed=method == "GET" and value.path != "/robots.txt",
                    )
                except SourceReadError as exc:
                    if getattr(exc, "http_status", None) == 429 and attempt < 2:
                        await asyncio.sleep(float(1.5 * (2 ** attempt)))
                        continue
                    raise


async def inspect_source(url: str, home: str, *, raw_body: bytes | None = None) -> dict:
    requested_url = url
    redirects = []
    stage = "url_validation"
    source_type = "pdf" if urlsplit(url).path.lower().endswith(".pdf") else "html"
    try:
        url = official_url(url, home)
        identity = {"requestedUrl": requested_url, "urlHandling": (
            "preserved" if url == requested_url else "fragment_removed"
        )}
        stage = "source_fetch"
        if raw_body is not None:
            raw = raw_body
        else:
            from app.services.official_source_redirects import read_official_source, same_path_redirect
            original_url = url
            raw, url, redirects = await asyncio.wait_for(
                read_official_source(url, home, public_request, redirects=redirects), timeout=12,
            )
            if redirects:
                identity.update(urlHandling="redirect_followed", finalUrl=url,
                                redirectChain=redirects)
                if same_path_redirect(redirects):
                    identity["url"] = original_url
        stage = "content_validation"
        if len(raw) > MAX_BYTES:
            raise SourceReadError("Source exceeds the safe research size limit.")
        if raw.lstrip().startswith(b"%PDF"):
            source_type = "pdf"
            stage = "pdf_parse"
            return {**await inspect_pdf(raw, url), **identity}
        if source_type == "pdf":
            raise SourceReadError("Official PDF URL did not return a PDF document.")
        if b"\x00" in raw[:500]:
            raise ValueError("This research tool needs a readable HTML page, not a binary document.")
        html = raw.decode("utf-8", errors="replace")
        from app.services.tru_delivery_source import materialize_delivery
        html = materialize_delivery(html, url)
        from app.services.worcester_course_source import materialize_english
        html = materialize_english(html, url)
        from app.services.scraper.extractors.fee import extract as extract_fee
        from app.services.scraper.extractors.english_test import extract as extract_english
        soup = BeautifulSoup(html, "html.parser")
        # Keep source extraction on the original HTML, but remove website
        # chrome and forms from the immutable text cited in chat.
        for node in soup.select("script,style,noscript"):
            node.decompose()
        evidence_soup = BeautifulSoup(str(soup), "html.parser")
        for node in evidence_soup.select("nav,footer,header,aside,select,[class*='related'],[role='navigation'],.elementor-location-header,.elementor-location-footer,.mobile-menu-bar-div,.elementor-nav-menu"):
            node.decompose()
        # Only strip small interactive forms (search/enquiry/newsletter).
        # Never strip page-wrapper <form> tags (e.g. ASP.NET WebForms <form id="form1">)
        # that contain <main>, <article>, <h1>, or the course body itself.
        for form_node in evidence_soup.select("form"):
            if (form_node.find(["main", "article", "h1"]) is not None
                    or len(form_node.get_text(" ", strip=True)) >= 1200):
                continue
            form_node.decompose()
        # An article can be just an image or a short course hero. Without a
        # substantive main, retain sanitized sibling sections as well.
        evidence_root = evidence_soup.find("main") or evidence_soup
        text = evidence_root.get_text(" ", strip=True)
        if len(text) < 150 and not re.search(
            r"^(?:Just a moment|Access denied|Attention Required)", text, re.I
        ):
            # A decorative image article may precede the actual course details
            # in sibling sections. An empty subtree is not an access challenge.
            # Keep the already chrome-stripped document rather than losing
            # details in sibling sections outside a short course hero.
            evidence_root = evidence_soup
            text = evidence_root.get_text(" ", strip=True)
        if len(text) < 150 or re.search(r"^(?:Just a moment|Access denied|Attention Required)", text, re.I):
            raise ValueError("The source returned a challenge or an empty page.")
        facts = []
        if "course-page-header-wrapper" in html:
            from app.services.scraper.extractors.study_mode import extract as extract_delivery
            for delivery in await extract_delivery(html, url):
                quote = delivery.snippet or ""
                if (delivery.method == "study_mode:course_header_fact" and quote
                        and " ".join(quote.split()).casefold() in " ".join(text.split()).casefold()):
                    facts.append({
                        "field": "study_mode", "value": delivery.value,
                        "normalized": delivery.normalized, "quote": quote,
                        "method": delivery.method,
                    })
        from app.services.scraper.extractors.intake import extract as extract_intake
        from app.services.scraper.extractors.selected_intake import INTAKE_FACTS_VERSION
        for extractor in (extract_fee, extract_english, extract_intake):
            for result in (await extractor(html, url))[:8]:
                # Some providers put the course-owned start selector before
                # <main>. Preserve its literal DOM quote rather than losing it
                # with navigation stripping, or inventing a citation.
                if result.method == "intake:selected_start_option" and result.snippet:
                    normalized_quote = " ".join(result.snippet.split()).casefold()
                    raw_text = " ".join(soup.get_text(" ", strip=True).split()).casefold()
                    if normalized_quote in raw_text and normalized_quote not in " ".join(text.split()).casefold():
                        text = result.snippet + "\n" + text
                if result.method == "intake:bedfordshire_admission_data" and result.snippet:
                    # Keep the literal, contiguous published JSON, not a
                    # synthesized quotation assembled from separate options.
                    if result.snippet in html:
                        text = text + "\n" + result.snippet
                facts.append({
                    "field": result.field_key, "value": result.value,
                    "normalized": result.normalized, "quote": result.snippet,
                    "method": result.method,
                })
        title = soup.title.get_text(" ", strip=True) if soup.title else urlsplit(url).path
        english_links = []
        fee_links = []
        owned_html_hrefs = {a["href"] for a in evidence_root.select("a[href]")}
        for anchor in soup.select("a[href]"):
            label = anchor.get_text(" ", strip=True) + " " + anchor["href"]
            english = bool(re.search(r"english|language.requirements", label, re.I))
            fee_pdf = bool(
                re.search(r"fee|tuition", label, re.I)
                and (urlsplit(anchor["href"]).path.lower().endswith(".pdf")
                     or re.search(r"\bPDF\b", anchor.get_text(" ", strip=True), re.I))
            )
            fee_html = bool(
                re.search(r"\btuition\b", label, re.I)
                and not urlsplit(anchor["href"]).path.lower().endswith(".pdf")
                and anchor["href"] in owned_html_hrefs
            )
            if not english and not fee_pdf and not fee_html:
                continue
            try:
                link = official_url(urljoin(url, anchor["href"]), home)
            except (ValueError, TypeError):
                continue
            if english and link not in english_links:
                english_links.append(link)
            if (fee_pdf or fee_html) and link not in fee_links:
                fee_links.append(link)
        from app.services.assistant_eligibility import domestic_evidence
        headings = evidence_soup.find_all("h1")
        eligibility_name = headings[0].get_text(" ", strip=True) if len(headings) == 1 else ""
        from app.services.scraper.excelsia_source import facts as excelsia_facts
        intake_facts = excelsia_facts(html, url)
        from app.services.english_html_tables import profiles, SCHEMA
        from app.services.english_course_cohorts import metadata as cohort_metadata
        cohort_data = cohort_metadata(html, url)
        for variant in cohort_data.get("variants", []):
            if variant["quote"] not in text:
                text += "\n" + variant["quote"]
        from app.services.document_course_scope import title_key
        identity_title = cohort_data.get("identity", "")
        awards = {"bachelor", "master", "arts", "science", "honours",
                  "beng", "meng", "bacc", "llb", "llm", "mba", "phd", "pgdip", "pgcert"}
        identity_words = title_key(identity_title)
        short_words = title_key(eligibility_name)
        course_title = eligibility_name
        if (eligibility_name and set(identity_words) & awards
                and tuple(w for w in identity_words if w not in awards)
                == tuple(w for w in short_words if w not in awards)):
            course_title = identity_title
            if course_title not in text:
                text = course_title + "\n" + text
        from app.services.assistant_online_exclusion import evidence as online_exclusion_evidence, SCHEMA as online_exclusion_schema
        from app.services.scraper.extractors.aru_linked_english import (
            referral as aru_referral, owned_sections as aru_sections, SCHEMA as aru_english_schema,
        )
        aru_scope = aru_referral(html, url)
        from app.services.assistant_non_course import evidence as non_course_evidence, SCHEMA as non_course_schema
        excerpts = evidence_excerpts(text, facts)
        # Identity-checked embedded admissions are independent source blocks,
        # not text concatenated with unrelated DOM or neighbouring options.
        for section in aru_sections(html, url):
            if not any(quote_in_source(section, {"text": item["text"]}) for item in excerpts):
                excerpts.append({"id": f"q{len(excerpts)}", "text": section})
        if aru_scope:
            # Keep the original referral as its own contiguous excerpt; never
            # append it to text and manufacture a new document boundary.
            if (quote_in_source(aru_scope["quote"], {"text": text}) or any(
                    quote_in_source(aru_scope["quote"], {"text": item["text"]}) for item in excerpts)):
                if not any(quote_in_source(aru_scope["quote"], {"text": item["text"]})
                           for item in excerpts):
                    excerpts.append({"id": f"q{len(excerpts)}", "text": aru_scope["quote"]})
            else:
                aru_scope = None
        return {
            "url": url, "title": title[:200], "sourceType": "html",
            "text": text[:24000], "_fullText": text, **identity,
            "_eligibilityName": eligibility_name,
            "courseTitle": course_title,
            "_excelsiaIntake": {"name": intake_facts.get("course_name"), "months": intake_facts.get("intake_months"),
                               "quote": intake_facts.get("_intake_snippet")},
            "_eligibilityQuote": domestic_evidence(html, eligibility_name) if eligibility_name else None,
            "facts": facts, "excerpts": excerpts, "verified": True,
            "_htmlExcerptsSchema": HTML_EXCERPTS_SCHEMA,
            "_htmlFeeLinksSchema": 1,
            "_deliveryFactsVersion": 1,
            "_onlineExclusionSchema": online_exclusion_schema,
            "_onlineExclusion": online_exclusion_evidence(html, url),
            "_nonCourseExclusionSchema": non_course_schema,
            "_nonCourseExclusion": non_course_evidence(html, url),
            "_intakeFactsVersion": INTAKE_FACTS_VERSION,
            "_englishTablesSchema": SCHEMA, "_englishTables": profiles(str(evidence_root)),
            "_aruEnglishScopeVersion": aru_english_schema,
            "_aruEnglishReferral": aru_scope,
            "_courseCohorts": cohort_data,
            "englishLinks": english_links[:8], "feeLinks": fee_links[:8],
        }
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failure_stage = getattr(exc, "failure_stage", None) or stage
        return {
            "url": url, "verified": False, "sourceType": source_type,
            **({"requestedUrl": requested_url, "urlHandling": (
                "preserved" if url == requested_url else "fragment_removed"
            )} if stage != "url_validation" else {}),
            "failureStage": failure_stage,
            **({"redirectChain": redirects, "finalUrl": redirects[-1]["to"],
                "urlHandling": "redirect_followed"} if redirects else {}),
            "sourceRequestAttempted": (
                False if failure_stage in {"robots", "url_validation"} else
                True if failure_stage in {"source_http", "content_validation", "pdf_parse"} else None
            ),
            **({"timedOut": True} if _timed_out(exc) else {}),
            "error": str(exc) if isinstance(exc, SourceReadError) else
            "Source check reached its time budget; this source remains unchecked."
            if _timed_out(exc) else
            f"Official {source_type.upper()} source could not be verified within the research limit.",
            **({"accessIssue": exc.access_issue} if isinstance(exc, SourceReadError) and exc.access_issue else {}),
            **({"httpStatus": exc.http_status} if isinstance(exc, SourceReadError) and exc.http_status is not None else {}),
            **({"restrictionKind": exc.restriction_kind} if isinstance(exc, SourceReadError) and exc.restriction_kind else {}),
            **({"redirectUrl": exc.redirect_url} if isinstance(exc, SourceReadError) and getattr(exc, "redirect_url", None) else {}),
        }


def quote_in_source(quote: str, source: dict) -> bool:
    normal = lambda text: " ".join(str(text).split()).casefold()
    # Extractor snippets can be synthesized summaries, not verbatim quotations.
    haystacks = [source.get("_fullText") or source.get("text", "")]
    return len(quote.strip()) >= 12 and any(normal(quote) in normal(text) for text in haystacks)


def read_path(value, path: str):
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


async def inspect_catalogue(config) -> dict:
    api = config.discovery.generic_search_api
    if not api or not api.enabled:
        return {"available": False, "note": "No configured catalogue API; use the guarded discovery repair for a complete scan."}
    try:
        raw = await public_request(api.url, method=api.method.upper(), body=api.body, params=api.params)
        document = json.loads(raw)
        items = read_path(document, api.root_path) if api.root_path else document
        if not isinstance(items, list):
            raise ValueError("Catalogue response did not contain a course list.")
        totals = [
            read_path(document, key) for key in (
                "TotalResults", "totalResults", "total",
                "response.resultPacket.resultsSummary.totalMatching",
            )
        ]
        total = next((n for n in totals if isinstance(n, int) and not isinstance(n, bool)), None)
        return {
            "available": True, "observed": len(items), "publishedTotal": total,
            "complete": total is not None and total == len(items),
            "note": "A bounded first-page check; not a complete scan unless its published total matches.",
        }
    except Exception:
        return {"available": False, "note": "Catalogue API could not be verified. No completeness claim is possible."}
