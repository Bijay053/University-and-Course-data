"""Entry point executed *inside* the code-repair sandbox subprocess.

It never receives credentials or a usable database. Before any application
module is imported, every outbound network connection is refused, so a
drafted change cannot fetch, exfiltrate or write anywhere except its own
temporary tree. Two modes:

  replay <input.json> <output.json>   re-run extract_course() on retained pages
  test   <output.json> <suite> ...    run the regression suites with pytest
"""
from __future__ import annotations

import json
import os
import socket
import sys


class SandboxNetworkDenied(OSError):
    pass


def _deny(*_args, **_kwargs):
    raise SandboxNetworkDenied("Network access is disabled in the code-repair sandbox")


def install_network_guard() -> None:
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def connect(self, address):
        if self.family == getattr(socket, "AF_UNIX", None):
            return original_connect(self, address)
        _deny()

    def connect_ex(self, address):
        if self.family == getattr(socket, "AF_UNIX", None):
            return original_connect_ex(self, address)
        _deny()

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.create_connection = _deny
    socket.getaddrinfo = _deny
    socket.gethostbyname = _deny


def course_payload(data) -> dict:
    """extract_course() nests extracted fields under ``payload``."""
    if isinstance(data, dict) and isinstance(data.get("payload"), dict):
        return data["payload"]
    return data if isinstance(data, dict) else {}


def _jsonable(value):
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return json.loads(json.dumps(value, default=str))


async def _replay(spec: dict) -> dict:
    import asyncio
    from urllib.parse import urlparse
    from app.services.scraper.config import get_config_for_host, set_uni_config
    from app.services.scraper.pipelines.single_course import extract_course
    from app.services.scraper.snapshot_context import replay_mode_scope

    uni = spec["university"]
    config_error = None
    try:
        cfg = get_config_for_host(
            hostname=(urlparse(uni["scrape_url"]).netloc or "").lower(),
            name=uni["name"], scrape_url=uni["scrape_url"], university_id=uni["id"],
            db_scrape_config=uni.get("scrape_config"), create_missing_stub=False,
        )
        set_uni_config(cfg)
    except Exception as exc:  # the drafted YAML itself may be invalid
        config_error = f"{type(exc).__name__}: {exc}"[:500]
    pages = []
    for page in spec["pages"]:
        item = {"key": page["key"], "url": page["url"], "values": None, "eligible": None, "error": None}
        if config_error:
            item["error"] = "config: " + config_error
            pages.append(item)
            continue
        try:
            with open(page["html_path"], encoding="utf-8", errors="replace") as handle:
                html = handle.read()
            with replay_mode_scope():
                data = await asyncio.wait_for(
                    extract_course(page["url"], html=html, use_ai_fallback=False),
                    timeout=float(spec.get("page_timeout", 60)))
            payload = course_payload(data)
            raw_ev = data.get("evidence") if isinstance(data, dict) and isinstance(data.get("evidence"), list) else []
            ev_by_field: dict[str, dict] = {}
            for ev in raw_ev:
                if not isinstance(ev, dict):
                    continue
                fk = str(ev.get("field_key") or "")
                if not fk:
                    continue
                # Prefer yaml_declarative or higher-confidence entries with a non-empty verbatim snippet
                prev = ev_by_field.get(fk)
                snip = str(ev.get("snippet") or "").strip()
                method = str(ev.get("method") or "")
                score = (2 if method.startswith("yaml_declarative") else 1 if snip else 0, float(ev.get("confidence") or 0.0))
                if prev is None or score >= prev["_score"]:
                    ev_by_field[fk] = {
                        "value": _jsonable(ev.get("value")),
                        "method": method,
                        "snippet": snip[:300],
                        "selector": str(ev.get("selector") or ""),
                        "grounded": bool(snip and not method.lower().startswith("gemini")),
                        "_score": score,
                    }
            for fk in list(ev_by_field):
                ev_by_field[fk].pop("_score", None)
            if not payload.get("course_name"):
                # An empty extraction is not a clean value: never let it count as a fix.
                item["error"] = "extraction produced no course data"
            else:
                item["values"] = {field: _jsonable(payload.get(field)) for field in spec["fields"]}
                item["evidence"] = ev_by_field
                # Track whether the extracted offering looks eligible (full-time, on-campus, international)
                # so cross-university replay detects dropped eligible courses.
                mode = str(payload.get("study_mode") or "").lower()
                load = str(payload.get("study_load") or "").lower()
                intl = payload.get("international_eligible")
                item["eligible"] = (
                    intl is not False
                    and "online only" not in mode
                    and mode != "online"
                    and load != "part time"
                )
        except Exception as exc:
            item["error"] = f"{type(exc).__name__}: {exc}"[:500]
        pages.append(item)
    return {"pages": pages, "configError": config_error}


async def _cross_replay(spec: dict) -> dict:
    """Replay stored snapshots across multiple universities in one sandbox run."""
    results = []
    for entry in spec.get("universities", []):
        uni_result = await _replay({
            "university": entry["university"],
            "pages": entry["pages"],
            "fields": spec["fields"],
            "page_timeout": spec.get("page_timeout", 45),
        })
        results.append({
            "universityId": entry["university"]["id"],
            "universityName": entry["university"]["name"],
            "configError": uni_result.get("configError"),
            "pages": uni_result["pages"],
        })
    return {"universities": results}


def load_replay_fixture(tests_dir: str | os.PathLike | None = None):
    """Load the exact (html, url, cfg) used by ``_replay`` for generated tests.

    Reads ``tests/_assistant_replay_fixture.html`` and ``tests/_assistant_replay_fixture.json``
    and builds ``cfg`` with the exact same ``get_config_for_host(...)`` call as ``_replay``.
    """
    from pathlib import Path
    from urllib.parse import urlparse
    from app.services.scraper.config import get_config_for_host

    base_tests = Path(tests_dir) if tests_dir is not None else (
        Path(__file__).resolve().parents[3] / "tests"
    )
    html_path = base_tests / "_assistant_replay_fixture.html"
    meta_path = base_tests / "_assistant_replay_fixture.json"
    html = html_path.read_text(encoding="utf-8", errors="replace")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    uni = meta["university"]
    cfg = get_config_for_host(
        hostname=(urlparse(uni["scrape_url"]).netloc or "").lower(),
        name=uni["name"],
        scrape_url=uni["scrape_url"],
        university_id=uni.get("id"),
        db_scrape_config=uni.get("scrape_config"),
        create_missing_stub=False,
    )
    return html, str(meta["url"]), cfg


def _selfcheck() -> dict:
    """Run ``apply_declarative_rules`` via ``load_replay_fixture()`` inside the sandbox."""
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules

    try:
        html, url, cfg = load_replay_fixture()
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:500], "values": {}, "ruleCount": 0}
    rules = list(getattr(getattr(cfg, "extraction", None), "declarative_rules", None) or [])
    payload: dict = {}
    evidence: list = []
    try:
        apply_declarative_rules(html, url, payload, evidence, rules)
    except Exception as exc:
        return {
            "error": f"{type(exc).__name__}: {exc}"[:500],
            "url": url,
            "ruleCount": len(rules),
            "values": {},
        }
    return {
        "error": None,
        "url": url,
        "ruleCount": len(rules),
        "values": {k: _jsonable(v) for k, v in payload.items()},
        "evidenceFields": sorted({str(e.get("field_key") or "") for e in evidence if isinstance(e, dict)}),
    }


def main(argv: list[str]) -> int:
    install_network_guard()
    mode = argv[1]
    if mode == "replay":
        import asyncio
        with open(argv[2], encoding="utf-8") as handle:
            spec = json.load(handle)
        result = asyncio.run(_replay(spec))
        with open(argv[3], "w", encoding="utf-8") as handle:
            json.dump(result, handle)
        return 0
    if mode == "cross_replay":
        import asyncio
        with open(argv[2], encoding="utf-8") as handle:
            spec = json.load(handle)
        result = asyncio.run(_cross_replay(spec))
        with open(argv[3], "w", encoding="utf-8") as handle:
            json.dump(result, handle)
        return 0
    if mode == "selfcheck":
        result = _selfcheck()
        with open(argv[2], "w", encoding="utf-8") as handle:
            json.dump(result, handle)
        return 0
    if mode == "test":
        import pytest
        output, suites = argv[2], argv[3:]
        code = pytest.main(["-q", "-c", os.devnull, "--rootdir", os.getcwd(), "-p", "no:cacheprovider",
                            "-o", "junit_family=xunit1", "--junitxml", output, *suites])
        return int(code)
    raise SystemExit(f"unknown mode {mode!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
