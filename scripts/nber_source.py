"""NBER-only acquisition and identity helpers. Standard library; no I/O on import."""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
import io
from http.client import HTTPException
import json
import os
import re
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import xml.etree.ElementTree as ET

RSS_URL = "https://www.nber.org/rss/new.xml"
REF_URL = "https://data.nber.org/nber_paper_chapter_metadata/tsv/ref.tsv"
MAX_BYTES = 32 * 1024 * 1024


def paper_number(value):
    value = str(value or "").strip().lower()
    match = re.fullmatch(r"(?:https?://(?:www\.)?nber\.org/papers/|https?://doi\.org/10\.3386/|doi:10\.3386/|10\.3386/|nber:)?(w\d{4,6})(?:[?#].*)?", value)
    return match.group(1) if match else ""


def nber_ids(row):
    return {n for value in [row.get("doi"), row.get("source_url"), *row.get("aliases", []), *(s.get("url") for s in row.get("sources", []))] if (n := paper_number(value))}


def names(raw):
    return [s.strip() for s in re.split(r"\s*(?:;|,|\s+and\s+|\s+&\s+)\s*", raw or "") if s.strip()]


def split_rss_title(title):
    return re.split(r"\s+--\s+by\s+", title, maxsplit=1, flags=re.I)


def date_value(value):
    """Keep input precision; never turn a year/month into its first day."""
    value = str(value or "").strip()
    for pattern, fmt, precision in [
        (r"\d{4}-\d{2}-\d{2}(?:(?:T| ).*)?", "%Y-%m-%d", 10),
        (r"\d{4}-\d{2}", "%Y-%m", 7),
        (r"\d{8}", "%Y%m%d", 10),
        (r"\d{6}", "%Y%m", 7),
        (r"\d{1,2}/\d{1,2}/\d{4}", "%m/%d/%Y", 10),
        (r"[A-Za-z]{4,9} \d{4}", "%B %Y", 7),
        (r"[A-Za-z]{3} \d{4}", "%b %Y", 7),
        (r"\d{4}", "%Y", 4),
    ]:
        if re.fullmatch(pattern, value):
            try:
                return datetime.strptime(value[:10] if len(value) > 10 and precision == 10 and value[4:5] == "-" else value, fmt).date().isoformat()[:precision]
            except ValueError:
                return ""
    try:
        return parsedate_to_datetime(value).date().isoformat()
    except (ValueError, TypeError, IndexError, OverflowError):
        return ""


def preferred_date(old, new):
    """Earliest known date; refine a shared month/year rather than erase precision."""
    if not new:
        return old or ""
    if not old:
        return new
    if new.startswith(old + "-"):
        return new
    if old.startswith(new + "-"):
        return old
    return min(old, new)


def intersects(value, start, end):
    if len(value) == 4:  # year-only is not enough for a recent-window recovery
        return False
    if len(value) == 7:
        return start[:7] <= value <= end[:7]
    return bool(value and start <= value <= end)


def canonical_title(title, normalize):
    title = split_rss_title(title or "")[0]
    return normalize(re.sub(r"^\s*DP\s*\d+\s*[:.\-]?\s*", "", title, flags=re.I))


def surnames(row, normalize):
    result = set()
    authors = list(row.get("authors") or [])
    parts = split_rss_title(row.get("title", ""))
    if len(parts) == 2:
        authors += [parts[1]]
    for field in authors:
        for person in names(field):
            n = normalize(person).split()
            if n:
                result.add(n[-1])
    return result


def nber_title_match(a, b, normalize):
    """Exact canonical title + corroborating authors; never collapse two NBER IDs."""
    a_ids, b_ids = nber_ids(a), nber_ids(b)
    if not (a_ids or b_ids) or (a_ids and b_ids and a_ids.isdisjoint(b_ids)):
        return False
    title = canonical_title(a.get("title"), normalize)
    if len(title) < 12 or title != canonical_title(b.get("title"), normalize):
        return False
    aa, bb = surnames(a, normalize), surnames(b, normalize)
    if not aa or not bb:
        return False
    if len(aa) == len(bb) == 1:
        return aa == bb
    return len(aa & bb) >= 2


def row(number, title, authors, issued, source, known_tags, abstract="", *, metadata_url="", release_date="", release_date_evidence=""):
    number = paper_number(number)
    title = str(title or "").strip()
    issued = date_value(issued)
    if not number or not title or not authors:
        raise ValueError("Invalid NBER paper number/title/authors")
    link = "https://www.nber.org/papers/" + number
    doi = "10.3386/" + number
    provenance = {"id": source["id"], "name": source["name"], "url": link}
    if issued:
        provenance["issue_date"] = issued
    if metadata_url:
        provenance["metadata_url"] = metadata_url
    if release_date:
        provenance["release_date"] = date_value(release_date)
        provenance["release_date_evidence"] = release_date_evidence
    abstract = abstract[:600]
    return {"title": title, "authors": authors, "abstract": abstract, "source_url": link,
            "doi": doi, "aliases": ["nber:" + number, "doi:" + doi], "first_public_date": preferred_date(issued, date_value(release_date)),
            "stage": "working-paper", "discipline": known_tags(title, abstract), "sources": [provenance]}


def rss_rows(body, source, known_tags, clean_html):
    root = ET.fromstring(body)
    if root.tag.lower() != "rss" or root.find("channel") is None:
        raise ValueError("Expected an RSS channel, not " + root.tag[:80])
    result = []
    for item in root.findall("channel/item"):
        def val(*keys):
            return next((x.strip() for key in keys if (x := item.findtext(key)) and x.strip()), "")
        number = paper_number(val("link", "guid"))
        if not number:
            raise ValueError("RSS item without an NBER paper ID")
        parts = split_rss_title(clean_html(val("title")))
        dc = [v.text.strip() for v in item.findall("{http://purl.org/dc/elements/1.1/}creator") if v.text and v.text.strip()]
        authors = names(parts[1]) if len(parts) == 2 else [p for s in dc for p in names(s)] or names(val("author"))
        # RSS publication date denotes feed release, not necessarily original issue date.
        released = date_value(val("pubDate", "{http://purl.org/dc/elements/1.1/}date"))
        result.append(row(number, parts[0], authors, "", source, known_tags,
                          clean_html(val("description", "{http://purl.org/rss/1.0/modules/content/}encoded")),
                          metadata_url=source.get("url", RSS_URL), release_date=released,
                          release_date_evidence=source.get("url", RSS_URL)))
    if not result or len({r["doi"] for r in result}) != len(result):
        raise ValueError("Empty or duplicate-ID NBER RSS")
    return result


def ref_rows(body, source, known_tags, start, end, *, min_total=10000):
    table = csv.DictReader(io.StringIO(body.decode("utf-8-sig"), newline=""), delimiter="\t", quoting=csv.QUOTE_NONE)
    required = {"paper", "author", "title", "issue_date", "doi"}
    if not required.issubset(table.fieldnames or []):
        raise ValueError("Unexpected official ref.tsv schema")
    result = []
    seen = set()
    for item in table:
        number = paper_number(item.get("paper"))
        if not number:
            continue  # excludes chapters, technical/historical series
        if number in seen:
            raise ValueError("Duplicate paper in official ref.tsv: " + number)
        seen.add(number)
        if None in item or any(item.get(k) is None for k in required):
            raise ValueError("Incomplete ref.tsv row")
        issued = date_value(item.get("issue_date"))
        if not issued:
            raise ValueError("Unrecognized NBER issue_date: " + str(item.get("issue_date"))[:40])
        if not intersects(issued, start, end):
            continue
        if item.get("doi") and paper_number(item["doi"]) != number:
            raise ValueError("Official paper number/DOI disagreement: " + number)
        result.append(row(number, item["title"], names(item["author"]), issued, source, known_tags, metadata_url=REF_URL))
    if len(seen) < min_total:
        raise ValueError("Official metadata snapshot unexpectedly small")
    if not result:
        raise ValueError("No recent official metadata; stale or unexpected response")
    return result


def safe_url(url):
    return re.sub(r"([?&]mailto=)[^&]*", r"\1REDACTED", url)


def fetch(url, parse, *, attempts=3, timeout=24, max_bytes=MAX_BYTES):
    """Retry response validation as well as transport, and report safe diagnostics."""
    failures = []
    for attempt in range(attempts):
        info = {"url": safe_url(url)}
        try:
            req = Request(url, headers={"User-Agent": "FrontierRadar/0.2 (public bibliographic metadata)", "Accept": "application/rss+xml, application/xml, text/plain, application/json, */*"})
            with urlopen(req, timeout=timeout) as resp:
                body = resp.read(max_bytes + 1)
                info.update(status=resp.status, final_url=safe_url(resp.geturl()), content_type=resp.headers.get("Content-Type", ""),
                            last_modified=resp.headers.get("Last-Modified", ""), bytes=len(body), sha256=sha256(body).hexdigest(),
                            body_kind="html" if re.match(rb"\s*(?:<!doctype html|<html\b)", body[:512], re.I) else "other")
                if resp.status != 200:
                    raise ValueError("Unexpected HTTP status " + str(resp.status))
                if resp.headers.get("Content-Length") and int(resp.headers["Content-Length"]) != len(body):
                    raise ValueError("Incomplete HTTP response")
                if len(body) > max_bytes:
                    raise ValueError("Response exceeds size limit")
                if info["body_kind"] == "html" or "text/html" in info["content_type"].lower():
                    raise ValueError("HTML received instead of metadata")
                return parse(body), info, failures
        except HTTPError as exc:
            info.update(status=exc.code, error=f"HTTP {exc.code}")
            failures.append(info)
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except (OSError, URLError, TimeoutError, HTTPException, ET.ParseError, ValueError, KeyError, TypeError, csv.Error) as exc:
            info["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            failures.append(info)
        if attempt + 1 < attempts:
            time.sleep(2 ** attempt)
    raise FetchFailure(failures)


class FetchFailure(RuntimeError):
    def __init__(self, attempts):
        self.attempts = attempts
        super().__init__(str(attempts[-1].get("error", "source unavailable")) if attempts else "source unavailable")


def crossref_rows(source, known_tags, clean_html, start, end):
    """Independent last resort: publisher-deposited DOI metadata, not an exact release archive."""
    collected, diagnostics, cursor = {}, [], "*"
    start_month = start[:7] + "-01"
    for _ in range(10):
        params = {"filter": f"prefix:10.3386,from-pub-date:{start_month},until-pub-date:{end}", "rows": 100,
                  "cursor": cursor, "select": "DOI,title,author,abstract,published-online,published,issued"}
        if os.environ.get("RADAR_CONTACT_EMAIL"):
            params["mailto"] = os.environ["RADAR_CONTACT_EMAIL"]
        url = "https://api.crossref.org/works?" + urlencode(params)
        def parse(body):
            message = json.loads(body)["message"]
            if not isinstance(message.get("items"), list):
                raise ValueError("Invalid Crossref response")
            return message
        message, info, failures = fetch(url, parse)
        diagnostics.extend(failures + [info])
        for item in message["items"]:
            number = paper_number(item.get("DOI"))
            if not number:
                continue
            date_parts = next((item[k]["date-parts"][0] for k in ("published-online", "published", "issued") if item.get(k, {}).get("date-parts") and item[k]["date-parts"][0]), [])
            issued = "-".join([str(date_parts[0])] + [f"{v:02d}" for v in date_parts[1:3]]) if date_parts else ""
            if not intersects(date_value(issued), start, end):
                continue
            authors = [" ".join(filter(None, [a.get("given"), a.get("family")])).strip() for a in item.get("author", [])]
            authors = [a for a in authors if a]
            collected[number] = row(number, clean_html((item.get("title") or [""])[0]), authors, issued, source, known_tags,
                                    clean_html(item.get("abstract", "")), metadata_url="https://api.crossref.org/works/10.3386/" + number)
        if len(message["items"]) < 100:
            break
        next_cursor = message.get("next-cursor")
        if not next_cursor or next_cursor == cursor:
            raise ValueError("Crossref cursor stalled")
        cursor = next_cursor
    else:
        raise ValueError("Crossref cursor page limit reached")
    if not collected:
        raise ValueError("No recent NBER Crossref records")
    return list(collected.values()), diagnostics


def load_nber(source, start, end, limit, known_tags, clean_html, *, recovery=False):
    """Reconcile current RSS with rolling publisher metadata; surface degraded coverage."""
    diagnostics, merged = {}, {}
    def add(rows):
        for item in rows:
            old = merged.get(item["doi"])
            if old:
                item["abstract"] = item["abstract"] or old["abstract"]
                item["first_public_date"] = preferred_date(old["first_public_date"], item["first_public_date"])
                old_source, new_source = old["sources"][0], item["sources"][0]
                provenance = {**old_source, **new_source}
                issue = preferred_date(old_source.get("issue_date"), new_source.get("issue_date"))
                if issue:
                    provenance["issue_date"] = issue
                if old_source.get("metadata_url") == REF_URL:
                    provenance["metadata_url"] = REF_URL
                item["sources"][0] = provenance
            merged[item["doi"]] = item
    def attempt(label, url, parse):
        try:
            rows, info, failures = fetch(url, parse)
            diagnostics[label] = {"status": "ok", "attempts": failures + [info], "count": len(rows)}
            add(rows)
            return info, rows
        except FetchFailure as exc:
            diagnostics[label] = {"status": "error", "attempts": exc.attempts}
            return {}, []
    rss_info, rss = attempt("rss", source.get("url", RSS_URL), lambda body: rss_rows(body, source, known_tags, clean_html))
    ref_info, refs = attempt("official_tsv", REF_URL, lambda body: ref_rows(body, source, known_tags, start, end))
    # A valid but old snapshot is not evidence of coverage of the latest weekly batch.
    today = date.fromisoformat(end)
    # Monday UTC daily run may precede the US Monday morning release.
    monday = (today - timedelta(days=today.weekday() or 7)).isoformat()
    modified = date_value(ref_info.get("last_modified"))
    latest_issue = max((r["first_public_date"] for r in refs if len(r["first_public_date"]) == 10), default="")
    snapshot_current = bool(modified and monday <= modified <= end and monday <= latest_issue <= end)
    rss_latest = max((r["sources"][0].get("release_date", "") for r in rss), default="")
    rss_current = bool(rss_latest and monday <= rss_latest <= end)
    # On a recovery run, RSS alone cannot close a potentially multi-week gap.
    if not snapshot_current and (not rss_current or recovery):
        try:
            rows, evidence = crossref_rows(source, known_tags, clean_html, start, end)
            diagnostics["crossref"] = {"status": "ok", "attempts": evidence, "count": len(rows)}
            add(rows)
        except Exception as exc:
            diagnostics["crossref"] = {"status": "error", "error": str(exc)[:200]}
    if not merged:
        return [], True, diagnostics
    # With only an issue-month snapshot or Crossref, the exact current release set is not proven.
    rss_ids = {r["doi"] for r in rss}
    ref_ids = {r["doi"] for r in refs}
    coverage = (snapshot_current and bool(refs) and rss_ids.issubset(ref_ids)) or (rss_current and not recovery)
    diagnostics["coverage"] = {"window_start": start, "window_end": end, "rss_current": rss_current,
                               "official_snapshot_current": snapshot_current, "latest_exact_issue_date": latest_issue, "recovery": recovery,
                               "note": "Snapshot freshness is a proxy, not proof of release completeness"}
    rows = sorted(merged.values(), key=lambda x: (x["sources"][0].get("release_date", ""), x["first_public_date"], x["doi"]), reverse=True)
    return rows[:limit], not coverage or len(rows) > limit, diagnostics
