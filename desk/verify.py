"""Deterministic citation checks. A claim survives only if every citation points to an accepted passage that
contains the quoted text, and every number in the claim appears in a quote or in a cited computed metric."""

from __future__ import annotations

import re

from .guard import normalize, quote_span
from .schemas import Claim, DocStatus, Document, Metric, Passage, Screening
from .store import Store

NSE_ANNOUNCEMENTS = "https://www.nseindia.com/companies-listing/corporate-filings-announcements"
_NUMBER = r"[-+]?\d[\d,]*(?:\.\d+)?"
_NUM = re.compile(rf"(?<![\w.]){_NUMBER}")
_RUPEE_PREFIX = r"₹|\b(?:rs\.?|inr)"
_RUPEE_UNIT = r"(?:lakhs?|lacs?|crores?|cr|millions?|billions?)\b"
_RUPEE_SCALES = {"l": 100_000, "c": 10_000_000, "m": 1_000_000, "b": 1_000_000_000}
_FIGURE = re.compile(
    rf"(?:(?P<currency>{_RUPEE_PREFIX})\s*)?"
    rf"(?P<number>(?(currency)|(?<![\w.])){_NUMBER})(?:\s*(?P<unit>{_RUPEE_UNIT}))?",
    re.I,
)
_TABLE_UNIT = re.compile(rf"^[ \t]*(?:{_RUPEE_PREFIX})[ \t]*(?P<unit>{_RUPEE_UNIT})[ \t]*\r?\n", re.I)
_TABLE_AMOUNT = re.compile(rf"^[ \t]*({_NUMBER})[ \t]*\r?$", re.M)
MIN_QUOTE = 12
# Dates are context, not figures: they are taken out before a claim's numbers are checked.
_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE = re.compile(
    rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b\d{{1,2}}[ -]{_MON}[ -,]*\d{{4}}\b|\b{_MON} \d{{1,2}},? \d{{4}}\b", re.I
)
_YEAR = re.compile(
    rf"\b(?:in|of|since|from|to|by|during|for|year|fy|cy|q[1-4])\s+(?:19|20)\d{{2}}\b(?!\s*{_RUPEE_UNIT})", re.I
)
_DAYS = re.compile(r"(?:\s*(?:,|and|or|to|&|/|-)\s*\d+)*\s*-?\s*(?:trading\s+|calendar\s+)?(?:days?|sessions?)\b", re.I)
_UP = re.compile(
    r"\b(?:rose|rise[ns]?|rising|increase[ds]?|increasing|grew|grow(?:s|ing|th)?|gain(?:ed|s)?|"
    r"jump(?:ed|s)?|surge[ds]?|climb(?:ed|s)?|higher)\b|\bup\s+(?:by\s+)?[+-]?\d",
    re.I,
)
_DOWN = re.compile(
    r"\b(?:fell|fall(?:s|en|ing)?|decline[ds]?|declining|decrease[ds]?|decreasing|drop(?:ped|s)?|"
    r"lower|slip(?:ped|s)?|plunge[ds]?|slump(?:ed|s)?|shrank|shrink(?:s|ing)?|tumble[ds]?)\b"
    r"|\bdown\s+(?:by\s+)?[+-]?\d",
    re.I,
)
NOT_PERCENT = {"beta_60d", "volume_z", "vol_ratio"}  # not fractions: never read as a percentage
SIGNED = ("ret_", "rel_")  # metrics whose sign is a direction (a fall is negative)
_WORD = re.compile(r"[a-z]{4,}")
_GENERIC = set(
    """company companies firm group shares share stock stocks quarter quarterly year years yearly annual
period reported report reports percent cent crore crores lakh lakhs million billion rupees according statement filing
said says with from that this which were have been will into than over also about their they there after before during
while against compared total versus basis points""".split()
)
_DIR_STEMS = {
    "rose",
    "rise",
    "risen",
    "risin",
    "incre",
    "grew",
    "grow",
    "grows",
    "growi",
    "growt",
    "gain",
    "gaine",
    "gains",
    "jump",
    "jumpe",
    "jumps",
    "surge",
    "climb",
    "highe",
    "fell",
    "fall",
    "falls",
    "falle",
    "falli",
    "decli",
    "decre",
    "drop",
    "dropp",
    "drops",
    "lower",
    "slip",
    "slipp",
    "slips",
    "plung",
    "slump",
    "shran",
    "shrin",
    "tumbl",
}
# A few accounting synonyms, so a faithful paraphrase still shares a topic with its quote.
_SYN = {
    "sales": {"reven"},
    "turno": {"reven"},
    "topli": {"reven"},
    "earni": {"profi"},
    "ebitd": {"profi"},
    "incom": {"reven", "profi"},
}


def _topics(text: str) -> set[str]:
    """Return normalized topic stems expanded through the synonym map."""
    out: set[str] = set()
    for w in _WORD.findall(text.lower()):
        s = w[:5]
        if w not in _GENERIC and s not in _DIR_STEMS:
            out |= _SYN.get(s, {s})
    return out


def _direction(text: str) -> int:
    """+1 if the text only says up, -1 if it only says down, 0 if neither or both."""
    up, down = bool(_UP.search(text)), bool(_DOWN.search(text))
    return int(up and not down) - int(down and not up)


def numbers(text: str) -> list[tuple[float, int]]:
    """(value, decimals) for each number written in the text; commas (incl. Indian grouping) removed."""
    out = []
    for m in _NUM.findall(text):
        raw = m.replace(",", "").lstrip("+")
        if not raw or raw in "-.":
            continue
        try:
            out.append((float(raw), len(raw.split(".")[1]) if "." in raw else 0))
        except ValueError:
            continue
    return out


def matches(value: float, decimals: int, pool: list[float]) -> bool:
    """True when a number matches one in the pool to the precision it was written with."""
    tol = 0.5 * 10 ** (-decimals) + 1e-9
    return any(abs(abs(value) - abs(p)) <= tol for p in pool)


def _amount_scale(figure: re.Match) -> int:
    """Return the multiplier for a rupee amount, or zero for an unqualified number."""
    unit = figure["unit"]
    if unit:
        scale = _RUPEE_SCALES[unit[0].lower()]
        # lakh and crore are rupee words; a bare "2 billion" could be dollars or shares
        return scale if figure.groupdict().get("currency") or unit[0].lower() in "lc" else 0
    return int(bool(figure["currency"]))


def source_url(doc: Document) -> str | None:
    """Return the attachment URL or, for attachmentless NSE records, the exchange's announcements page."""
    url = doc.meta.get("url")
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        return url
    if doc.company and doc.meta.get("exchange_record") == "NSE corporate announcements":
        return NSE_ANNOUNCEMENTS
    return None


def citation_span(passage: Passage, quote: str) -> tuple[int, int] | None:
    """Locate a quote within its cited passage and return document-relative offsets."""
    span = quote_span(passage.text, quote, min_length=MIN_QUOTE)
    return (passage.start + span[0], passage.start + span[1]) if span else None


def _as_filed(quote: str, text: str) -> str:
    """Return the quote in the passage's own words when the model copied our escaping of & < > along with it.

    Passages reach a model through `html.escape`, once or, inside a tool result, twice. A quote that is there as it
    stands stays as it is, and one that is not there either way comes back unchanged.
    """
    haystack, plain = normalize(text), quote
    for _ in range(3):
        if normalize(plain).strip(" .\"'") in haystack:
            return plain
        plain = plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")  # html.escape, backwards
    return quote


def check_claim(
    claim: Claim, store: Store, screening: dict[str, Screening], metrics: dict[str, Metric] | None = None
) -> Claim:
    """Check a claim's citations and numbers against its sources; mark it verified or record why not."""
    metrics = metrics or {}
    c = claim.model_copy(deep=True)
    c.verified, c.failure = False, ""
    if not c.citations and not c.metric_ids:
        c.failure = "no source"
        return c
    pool: list[tuple[float, str, int]] = []  # (normalized value, source kind, amount scale)
    windows: list[float] = []
    claim_dir, topics = _direction(c.text), set()
    for cit in c.citations:
        p = store.passages.get(cit.passage_id)
        if p is None or p.doc_id != cit.doc_id:
            c.failure = f"cited passage {cit.passage_id} does not exist"
            return c
        sc = screening.get(cit.doc_id)
        if sc is None or sc.status != DocStatus.ACCEPTED:
            c.failure = f"cited document {cit.doc_id} was screened out ({sc.status.value if sc else 'unknown'})"
            return c
        doc = store.docs[cit.doc_id]
        if doc.company not in (None, c.company):
            c.failure = f"cited document {cit.doc_id} is about another company"
            return c
        cit.quote = _as_filed(cit.quote, p.text)
        q = normalize(cit.quote).strip(" .\"'")
        if len(q) < MIN_QUOTE or q not in normalize(p.text):
            c.failure = f"quote not found in {cit.passage_id}"
            return c
        if span := citation_span(p, cit.quote):
            cit.start, cit.end = span
        cit.url = source_url(doc)
        quote_dir = _direction(cit.quote)
        if claim_dir and quote_dir and claim_dir != quote_dir:
            c.failure = (
                f"claim says {'up' if claim_dir > 0 else 'down'} but the quote in {cit.passage_id} says the opposite"
            )
            return c
        topics |= _topics(cit.quote)
        for figure in _FIGURE.finditer(cit.quote):
            scale = _amount_scale(figure)
            pool.extend((value * (scale or 1), "quote", scale) for value, _ in numbers(figure["number"]))
        # A table can declare its currency units on a separate line before the quoted rows.
        if header := _TABLE_UNIT.match(p.text):
            scale = _amount_scale(header)
            for cell in _TABLE_AMOUNT.findall(cit.quote):
                pool.extend((value * scale, "quote", scale) for value, _ in numbers(cell))
    claim_topics = _topics(c.text)
    if c.citations and claim_topics and not claim_topics & topics:
        c.failure = "the quotes do not mention what the claim is about"
        return c
    for mid in c.metric_ids:
        m = metrics.get(mid)
        if m is None or m.company != c.company:
            c.failure = f"unknown metric {mid}"
            return c
        kind = ("up" if m.value >= 0 else "down") if m.name.startswith(SIGNED) else "metric"
        pool.append((m.value, kind, 0))
        if m.name not in NOT_PERCENT:
            pool.append((m.value * 100, kind, 0))
        windows += [v for v, _ in numbers(m.window.split(",")[0])]  # the window length, e.g. "20 trading days"
    text = _YEAR.sub(" ", _DATE.sub(" ", c.text))
    for mt in _FIGURE.finditer(text):
        parsed = numbers(mt["number"])
        if not parsed:
            continue
        value, dec = parsed[0]
        scale = _amount_scale(mt)
        tol = 0.5 * 10 ** (-dec)
        amount = abs(value) * (scale or 1)
        hits = [
            kind
            for p, kind, source_scale in pool
            if (scale and source_scale or max(scale, source_scale) <= 1)
            and abs(amount - abs(p)) <= tol * (scale or 1) + 1e-9
        ]
        if not hits:
            if not scale and _DAYS.match(text, mt.end()) and any(abs(value - w) <= tol + 1e-9 for w in windows):
                continue  # "20 trading days": the length of a cited metric's window
            c.failure = f"number {value:g} is not in any cited source"
            return c
        sign = mt["number"][0]
        want = (
            "down" if sign == "-" or (sign != "+" and claim_dir < 0) else "up" if sign == "+" or claim_dir > 0 else None
        )
        if want and all(k in ("up", "down") for k in hits) and want not in hits:
            c.failure = f"number {value:g} has the opposite direction to the cited metric"
            return c
    c.verified = True
    return c


def faithfulness(claims: list[Claim]) -> dict:
    """Share of claims that passed verification, with a count of each failure reason."""
    total = len(claims)
    ok = sum(c.verified for c in claims)
    reasons: dict[str, int] = {}
    for c in claims:
        if not c.verified:
            key = re.sub(r"\S*#p\d+|\b[A-Z]?\d[\w-]*\b", "*", c.failure)
            reasons[key] = reasons.get(key, 0) + 1
    return {
        "claims": total,
        "verified": ok,
        "dropped": total - ok,
        "rate": round(ok / total, 3) if total else None,
        "drop_reasons": reasons,
    }
