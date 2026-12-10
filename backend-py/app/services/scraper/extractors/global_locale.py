"""Global locale, currency, number/date normalization, language detection,
and country-specific visa/eligibility signals for ANY university worldwide.
"""
from __future__ import annotations

import re
from typing import Any

# Arabic-Indic and Eastern Arabic-Indic digit translation table
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

COUNTRY_DEFAULT_CURRENCY: dict[str, str] = {
    "GB": "GBP", "UK": "GBP",
    "AU": "AUD",
    "CA": "CAD",
    "NZ": "NZD",
    "MY": "MYR",
    "US": "USD",
    "IE": "EUR", "DE": "EUR", "FR": "EUR", "ES": "EUR", "NL": "EUR", "IT": "EUR", "FI": "EUR", "AT": "EUR",
    "SG": "SGD",
    "CH": "CHF",
    "JP": "JPY",
    "SE": "SEK", "NO": "NOK", "DK": "DKK",
}

CURRENCY_PREFIX_MAP: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?<![A-Za-z])(?:CA\$|C\$|CAD\b)", re.I), "CAD"),
    (re.compile(r"(?<![A-Za-z])(?:AU\$|A\$|AUD\b)", re.I), "AUD"),
    (re.compile(r"(?<![A-Za-z])(?:NZ\$|NZD\b)", re.I), "NZD"),
    (re.compile(r"(?<![A-Za-z])(?:RM|MYR)\b", re.I), "MYR"),
    (re.compile(r"(?<![A-Za-z])(?:S\$|SGD\b)", re.I), "SGD"),
    (re.compile(r"(?<![A-Za-z])(?:US\$|USD\b)", re.I), "USD"),
    (re.compile(r"\bGBP\b|£", re.I), "GBP"),
    (re.compile(r"\bEUR\b|€", re.I), "EUR"),
    (re.compile(r"\bCHF\b", re.I), "CHF"),
    (re.compile(r"\bJPY\b|¥", re.I), "JPY"),
    (re.compile(r"\bSEK\b", re.I), "SEK"),
]

# Multilingual month names → canonical English month
MULTILINGUAL_MONTHS: dict[str, str] = {
    # English
    "jan": "January", "january": "January", "feb": "February", "february": "February",
    "mar": "March", "march": "March", "apr": "April", "april": "April", "may": "May",
    "jun": "June", "june": "June", "jul": "July", "july": "July", "aug": "August", "august": "August",
    "sep": "September", "sept": "September", "september": "September",
    "oct": "October", "october": "October", "nov": "November", "november": "November",
    "dec": "December", "december": "December",
    # German
    "januar": "January", "februar": "February", "märz": "March", "maerz": "March",
    "mai": "May", "juni": "June", "juli": "July", "oktober": "October", "dezember": "December",
    # French
    "janvier": "January", "février": "February", "fevrier": "February", "mars": "March",
    "avril": "April", "juin": "June", "juillet": "July", "août": "August", "aout": "August",
    "septembre": "September", "octobre": "October", "novembre": "November", "décembre": "December", "decembre": "December",
    # Spanish
    "enero": "January", "febrero": "February", "marzo": "March", "abril": "April",
    "mayo": "May", "junio": "June", "julio": "July", "agosto": "August",
    "septiembre": "September", "octubre": "October", "noviembre": "November", "diciembre": "December",
    # Malay / Indonesian
    "januari": "January", "februari": "February", "mac": "March", "mei": "May",
    "ogos": "August", "disember": "December",
}

_MONTH_TOKEN_RE = re.compile(
    r"\b(" + "|".join(sorted(MULTILINGUAL_MONTHS.keys(), key=len, reverse=True)) + r")(?:\s+(20\d{2}))?\b",
    re.I,
)

# Academic calendar term → typical intake months by country
_ACADEMIC_TERM_MONTHS: dict[str, dict[str, list[str]]] = {
    "AU": {"semester 1": ["February"], "semester 2": ["July"], "trimester 1": ["March"], "trimester 2": ["July"], "trimester 3": ["November"]},
    "NZ": {"semester 1": ["February"], "semester 2": ["July"], "trimester 1": ["March"], "trimester 2": ["July"], "trimester 3": ["November"]},
    "MY": {"semester 1": ["February"], "semester 2": ["September"], "trimester 1": ["January"], "trimester 2": ["May"], "trimester 3": ["September"]},
    "UK": {"semester 1": ["September"], "semester 2": ["January"], "autumn": ["September"], "spring": ["January"]},
    "CA": {"fall": ["September"], "autumn": ["September"], "winter": ["January"], "spring": ["May"], "summer": ["May"]},
    "DEFAULT": {"semester 1": ["September"], "semester 2": ["January"], "fall": ["September"], "winter": ["January"]},
}

# Multilingual duration unit mapping
_DURATION_UNITS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:years?|yrs?|jahre?n?|ans?|années?|años?|tahun)\b", re.I), "Years"),
    (re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:months?|mos?|monate?n?|mois|meses?|bulan)\b", re.I), "Months"),
    (re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:semesters?|semestres?|semestre)\b", re.I), "Semesters"),
    (re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(?:weeks?|wks?|wochen?|semaines?|semanas?|minggu)\b", re.I), "Weeks"),
]


def normalize_digits(text: str) -> str:
    """Convert Arabic-Indic / Eastern Arabic digits to ASCII 0-9."""
    return str(text or "").translate(_ARABIC_DIGITS)


def parse_locale_number(text: str) -> float | None:
    """Parse international number formats: 17,600 / 1.234,50 / 1 234,50 / 17 600 / ٣٥٠٠٠."""
    s = normalize_digits(text)
    # Match candidate numeric tokens with separators (comma, dot, space, NBSP)
    m = re.search(r"(?<![A-Za-z0-9])(\d{1,3}(?:[., \u00a0]\d{3})+(?:[.,]\d{1,2})?|\d{3,6}(?:[.,]\d{1,2})?)(?![A-Za-z0-9])", s)
    if not m:
        return None
    raw = m.group(1).replace("\u00a0", " ").strip()
    # European format: 1.234,50 or 1 234,50 -> decimal comma
    if re.search(r",\d{1,2}$", raw) and ("." in raw or " " in raw or raw.count(",") == 1):
        cleaned = raw.replace(".", "").replace(" ", "").replace(",", ".")
    # Dot-thousands without decimals: 17.600 or 1.234.567
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
        cleaned = raw.replace(".", "")
    else:
        cleaned = raw.replace(",", "").replace(" ", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def detect_currency(text: str, *, country_code: str | None = None) -> str | None:
    for pat, code in CURRENCY_PREFIX_MAP:
        if pat.search(text or ""):
            return code
    if "$" in (text or ""):
        cc = (country_code or "").upper()
        return COUNTRY_DEFAULT_CURRENCY.get(cc, "USD")
    if country_code:
        return COUNTRY_DEFAULT_CURRENCY.get(country_code.upper())
    return None


def detect_fee_term(text: str) -> str | None:
    low = normalize_digits(text or "").lower()
    if re.search(r"\b(?:per\s+year|/\s*year|/\s*yr|annual(?:ly)?|p\.?a\.?|pro\s+jahr|par\s+an|por\s+año|setahun|tahunan)\b", low):
        return "Annual"
    if re.search(r"\b(?:per\s+semester|/\s*semester|pro\s+semester|par\s+semestre|por\s+semestre|per\s+term)\b", low):
        return "Per Semester"
    if re.search(r"\b(?:per\s+credit|/\s*credit|per\s+unit|per\s+ects)\b", low):
        return "Per Credit"
    if re.search(r"\b(?:per\s+module|/\s*module|per\s+subject)\b", low):
        return "Per Module"
    if re.search(r"\b(?:full\s+course|total\s+(?:tuition|fee|programme|program|cost)|per\s+course|entire\s+programme|keseluruhan)\b", low):
        return "Full Course"
    return None


def parse_multilingual_duration(text: str) -> tuple[str | None, str | None]:
    s = normalize_digits(text or "")
    for pat, unit in _DURATION_UNITS:
        m = pat.search(s)
        if m:
            val = m.group(1).replace(",", ".")
            return val, unit
    return None, None


def extract_multilingual_months(text: str, *, country_code: str | None = None) -> list[str]:
    s = normalize_digits(text or "")
    months: list[str] = []
    for m in _MONTH_TOKEN_RE.finditer(s):
        canon = MULTILINGUAL_MONTHS.get(m.group(1).lower())
        if canon and canon not in months:
            months.append(canon)
    if not months:
        cc = (country_code or "DEFAULT").upper()
        table = _ACADEMIC_TERM_MONTHS.get(cc, _ACADEMIC_TERM_MONTHS["DEFAULT"])
        low = s.lower()
        for term, mlist in table.items():
            if re.search(rf"\b{re.escape(term)}\b", low):
                for mn in mlist:
                    if mn not in months:
                        months.append(mn)
    return months


def detect_page_language(html: str) -> str:
    """Detect ISO-639-1 language code from <html lang=...> or content keywords."""
    m = re.search(r'<html[^>]+lang=["\']([a-zA-Z]{2,3})(?:-[a-zA-Z0-9]+)?["\']', html or "", re.I)
    if m:
        return m.group(1).lower()
    low = (html or "")[:6000].lower()
    if re.search(r"\b(?:studiengebühren|studienbeginn|regelstudienzeit|zulassung)\b", low):
        return "de"
    if re.search(r"\b(?:frais\s+de\s+scolarité|durée\s+des\s+études|rentrée|étudiants\s+internationaux)\b", low):
        return "fr"
    if re.search(r"\b(?:matrícula|duración|estudiantes\s+internacionales|inicio\s+de\s+clases)\b", low):
        return "es"
    if re.search(r"\b(?:yuran\s+pengajian|tempoh\s+pengajian|pelajar\s+antarabangsa)\b", low):
        return "ms"
    return "en"


def detect_country_from_url(url: str) -> str | None:
    u = (url or "").lower()
    if ".ac.uk" in u or ".co.uk" in u or ".uk/" in u:
        return "UK"
    if ".edu.au" in u or ".au/" in u:
        return "AU"
    if ".ac.nz" in u or ".nz/" in u:
        return "NZ"
    if ".edu.my" in u or ".my/" in u:
        return "MY"
    if ".ca/" in u or u.endswith(".ca"):
        return "CA"
    if ".de/" in u:
        return "DE"
    if ".fr/" in u:
        return "FR"
    if ".es/" in u:
        return "ES"
    if ".edu.sg" in u or ".sg/" in u:
        return "SG"
    if ".edu/" in u:
        return "US"
    return None


def detect_country_eligibility_signals(html: str, *, country_code: str | None = None) -> dict[str, Any]:
    """Extract country-specific international visa & eligibility signals from page HTML."""
    text = normalize_digits(re.sub(r"<[^>]+>", " ", html or ""))
    cc = (country_code or "").upper()
    signals: dict[str, Any] = {
        "country": cc or None,
        "cricosCode": None,
        "ukviStudentRoute": False,
        "dliNumber": None,
        "pgwpEligible": False,
        "nzqaApproved": False,
        "mqaEmgs": False,
        "visaBlockingFlags": [],
    }
    m_cricos = re.search(r"\bCRICOS(?:\s+(?:Course\s+)?Code)?[:\s#-]*([0-9]{5,7}[A-Z])\b", text, re.I)
    if m_cricos:
        signals["cricosCode"] = m_cricos.group(1).upper()
    if re.search(r"\b(?:UKVI|Student\s+route|Student\s+visa\s+sponsor)\b", text, re.I):
        signals["ukviStudentRoute"] = True
    m_dli = re.search(r"\bDLI\s*(?:#|number|code)?[:\s-]*([O0][0-9]{10,12})\b", text, re.I)
    if m_dli:
        signals["dliNumber"] = m_dli.group(1).upper()
    if re.search(r"\b(?:PGWP|Post[- ]Graduation\s+Work\s+Permit)\b", text, re.I):
        signals["pgwpEligible"] = True
    if re.search(r"\bNZQA\b", text, re.I):
        signals["nzqaApproved"] = True
    if re.search(r"\b(?:MQA|EMGS|Malaysian\s+Qualifications\s+Agency)\b", text, re.I):
        signals["mqaEmgs"] = True

    if re.search(r"\b(?:not\s+eligible\s+for\s+(?:a\s+)?student\s+visa|part[- ]?time\s+only|online\s+only|distance\s+learning\s+only)\b", text, re.I):
        signals["visaBlockingFlags"].append("visa_ineligible_delivery_or_load")
    if re.search(r"\b(?:domestic\s+students?\s+only|home\s+students?\s+only|uk\s+students?\s+only|not\s+available\s+to\s+international)\b", text, re.I):
        signals["visaBlockingFlags"].append("domestic_only")
    return signals
