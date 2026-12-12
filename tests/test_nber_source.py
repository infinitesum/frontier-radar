import sys
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from io import BytesIO
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import nber_source as n

SOURCE = {"id": "nber", "name": "NBER Working Papers", "url": n.RSS_URL}
TAGS = lambda title, abstract: "other"
CLEAN = lambda text: text or ""
NORMALIZE = lambda value: " ".join(__import__("re").sub(r"[^a-z0-9 ]", " ", value.lower()).split())
RSS = b'''<rss><channel><item><title>Example Title -- by Alice Smith, Bob Jones</title><link>https://www.nber.org/papers/w12345#fromrss</link><pubDate>Mon, 07 Dec 2026 09:00:00 GMT</pubDate><description>Abstract</description></item></channel></rss>'''
REF = b'paper\tauthor\ttitle\tissue_date\tdoi\nw12345\tAlice Smith, Bob Jones\tExample Title\t2026-11\t10.3386/w12345\n'


class Response(BytesIO):
    def __init__(self, body, content_type="text/xml", modified="Mon, 07 Dec 2026 15:00:00 GMT"):
        super().__init__(body)
        self.status = 200
        self.headers = {"Content-Type": content_type, "Last-Modified": modified, "Content-Length": str(len(body))}
    def geturl(self):
        return n.RSS_URL


class NBERTests(unittest.TestCase):
    def test_rss_and_date(self):
        out = n.rss_rows(RSS, SOURCE, TAGS, CLEAN)[0]
        self.assertEqual(out["authors"], ["Alice Smith", "Bob Jones"])
        self.assertEqual(out["source_url"], "https://www.nber.org/papers/w12345")
        self.assertEqual(out["first_public_date"], "2026-12-07")
        self.assertEqual(out["sources"][0]["release_date"], "2026-12-07")
        self.assertNotIn("issue_date", out["sources"][0])
        self.assertEqual(n.date_value("2026-11"), "2026-11")
        self.assertEqual(n.date_value("20261207"), "2026-12-07")
        self.assertEqual(n.date_value("2026-02-30"), "")
        self.assertEqual(n.preferred_date("2026-12-07", "2026-12"), "2026-12-07")
        self.assertEqual(n.preferred_date("2026-12", "2026-12-07"), "2026-12-07")

    def test_rss_rejects_wrong_payloads(self):
        for body in (b"<rss><channel><item></channel></rss>", b"<html><body>Service unavailable</body></html>", b"<rss><channel/></rss>"):
            with self.subTest(body=body), self.assertRaises((ValueError, ET.ParseError)):
                n.rss_rows(body, SOURCE, TAGS, CLEAN)

    @patch.object(n.time, "sleep")
    @patch.object(n, "urlopen")
    def test_retry_transport_and_parse(self, urlopen, sleep):
        urlopen.side_effect = [HTTPError(n.RSS_URL, 503, "unavailable", {}, None), Response(b"<rss><x></rss>"), Response(RSS)]
        rows, info, failures = n.fetch(n.RSS_URL, lambda b: n.rss_rows(b, SOURCE, TAGS, CLEAN))
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(failures), 2)
        self.assertEqual(failures[0]["status"], 503)
        self.assertIn("ParseError", failures[1]["error"])
        self.assertEqual(len(info["sha256"]), 64)

    @patch.object(n.time, "sleep")
    @patch.object(n, "urlopen")
    def test_timeout_and_html(self, urlopen, sleep):
        urlopen.side_effect = [TimeoutError("timed out"), Response(b"<html>Error</html>", "text/html"), Response(b"<rss><channel/></rss>")]
        with self.assertRaises(n.FetchFailure) as raised:
            n.fetch(n.RSS_URL, lambda b: n.rss_rows(b, SOURCE, TAGS, CLEAN))
        self.assertEqual(len(raised.exception.attempts), 3)
        self.assertEqual(raised.exception.attempts[1]["body_kind"], "html")

    def test_official_ref_precision_and_schema(self):
        rows = n.ref_rows(REF, SOURCE, TAGS, "2026-11-15", "2026-12-12", min_total=1)
        self.assertEqual(rows[0]["first_public_date"], "2026-11")
        self.assertEqual(rows[0]["sources"][0]["issue_date"], "2026-11")
        with self.assertRaises(ValueError):
            n.ref_rows(b"paper\ttitle\nw12345\tFoo", SOURCE, TAGS, "2026-11-15", "2026-12-12", min_total=1)
        with self.assertRaises(ValueError):
            n.ref_rows(REF, SOURCE, TAGS, "2026-11-15", "2026-12-12")

    @patch.object(n, "crossref_rows")
    @patch.object(n, "fetch")
    def test_recovery_fallback_and_no_false_complete(self, fetch, crossref):
        rows = n.ref_rows(REF, SOURCE, TAGS, "2026-11-15", "2026-12-12", min_total=1)
        fetch.side_effect = [n.FetchFailure([{"error": "mismatched tag"}]), (rows, {"last_modified": "Mon, 07 Dec 2026 15:00:00 GMT"}, [])]
        crossref.side_effect = RuntimeError("unavailable")
        out, truncated, diag = n.load_nber(SOURCE, "2026-11-15", "2026-12-12", 250, TAGS, CLEAN, recovery=True)
        self.assertEqual(len(out), 1)
        self.assertTrue(truncated)  # November issue alone cannot prove December batch completeness
        self.assertEqual(diag["rss"]["status"], "error")

    @patch.object(n, "crossref_rows")
    @patch.object(n, "fetch")
    def test_official_current_and_cap(self, fetch, crossref):
        a = n.row("w12345", "First example title", ["Alice Smith"], "2026-12-07", SOURCE, TAGS)
        b = n.row("w12346", "Second example title", ["Bob Jones"], "2026-12-07", SOURCE, TAGS)
        fetch.side_effect = [n.FetchFailure([{"error": "503"}]), ([a, b], {"last_modified": "Mon, 07 Dec 2026 15:00:00 GMT"}, [])]
        out, truncated, diag = n.load_nber(SOURCE, "2026-11-15", "2026-12-12", 1, TAGS, CLEAN, recovery=True)
        self.assertEqual(len(out), 1)
        self.assertTrue(truncated)
        crossref.assert_not_called()

    @patch.object(n, "crossref_rows")
    @patch.object(n, "fetch")
    def test_all_sources_fail(self, fetch, crossref):
        fetch.side_effect = n.FetchFailure([{"error": "503"}])
        crossref.side_effect = RuntimeError("unavailable")
        out, truncated, diag = n.load_nber(SOURCE, "2026-11-15", "2026-12-12", 250, TAGS, CLEAN, recovery=True)
        self.assertEqual(out, [])
        self.assertTrue(truncated)
        self.assertEqual(diag["crossref"]["status"], "error")

    def test_cross_source_identity(self):
        a = n.row("w36091", "Climate Risk in Dynamic Spatial Equilibrium", ["Adrien Bilal", "Santiago Franco", "Esteban Rossi-Hansberg"], "2026-12", SOURCE, TAGS)
        b = {"title": "DP22231 Climate Risk in Dynamic Spatial Equilibrium", "authors": ["Adrien Bilal, Santiago Franco, Esteban Rossi-Hansberg"], "aliases": ["cepr:22231"]}
        self.assertTrue(n.nber_title_match(a, b, NORMALIZE))
        self.assertFalse(n.nber_title_match(a, {**b, "aliases": ["nber:w12345"]}, NORMALIZE))
        self.assertFalse(n.nber_title_match(a, {**b, "authors": ["Other Author"]}, NORMALIZE))


if __name__ == "__main__":
    unittest.main()
