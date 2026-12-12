import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ingest
from backfill_nber import backfill
from nber_source import row

MANIFEST = Path(__file__).resolve().parents[1] / "data/nber_backfills/2026-12-07.json"
SOURCE = {"id": "nber", "name": "NBER Working Papers"}


class NBERBackfillTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.db = {"papers": []}
        existing = {
            "w36102": ("DP22245 Relationships and Responsibility", "Laura Boudreau, Julia Cajal-Grossi, Canyon Keanu Can, Rocco Macchiavello"),
            "w36099": ("DP22239 The Limits of Capital: Grant and Loan Experiments with an Anti-Poverty Program in Uganda", "Lasse Brune, Kim Cramer, Dean Karlan, Natalia Seimel, Christopher Udry"),
            "w36091": ("DP22231 Climate Risk in Dynamic Spatial Equilibrium", "Adrien Bilal, Santiago Franco, Esteban Rossi-Hansberg"),
        }
        for p in self.manifest["papers"]:
            if p["paper"] not in existing:
                continue
            title, author = existing[p["paper"]]
            alias = p["existing_cepr_alias"]
            url = "https://cepr.org/publications/dp" + alias.split(":")[1]
            item = {"title": title, "authors": [author], "abstract": "", "source_url": url,
                    "doi": "", "aliases": [alias], "first_public_date": "2026-12-04",
                    "stage": "working-paper", "discipline": "other", "sources": [{"id": "cepr", "name": "CEPR", "url": url}]}
            ingest.upsert(self.db["papers"], item, "2026-12-04")

    def test_manifest_add_merge_idempotence_and_dates(self):
        ids = {p["id"] for p in self.db["papers"]}
        counts, _ = backfill(self.db, self.manifest, "2026-12-12")
        self.assertEqual((counts["added"], counts["updated"]), (22, 3))
        self.assertEqual(len(self.db["papers"]), 25)
        self.assertTrue(ids.issubset({p["id"] for p in self.db["papers"]}))
        paper = next(p for p in self.db["papers"] if "nber:w35995" in p["aliases"])
        self.assertEqual(paper["first_public_date"], "2026-11")
        self.assertEqual(paper["sources"][0]["release_date"], "2026-12-07")
        normal = next(p for p in self.db["papers"] if "nber:w36110" in p["aliases"])
        self.assertEqual(normal["first_public_date"], "2026-12-07")
        self.assertEqual(normal["sources"][0]["issue_date"], "2026-12")
        self.assertEqual(normal["discovered_at"], "2026-12-12")
        old = copy.deepcopy(self.db)
        counts, _ = backfill(self.db, self.manifest, "2026-12-13")
        self.assertEqual(counts["unchanged"], 25)
        self.assertEqual(self.db, old)

    def test_source_fragment_and_precision(self):
        p = row("w12345", "An Example for NBER Deduplication", ["Alice Smith", "Bob Jones"], "2026-12-07", SOURCE, ingest.known_tags)
        p["source_url"] += "#fromrss"
        p["sources"][0]["url"] += "#fromrss"
        papers = []
        ingest.upsert(papers, p, "2026-12-07")
        fixed = row("w12345", "An Example for NBER Deduplication", ["Alice Smith", "Bob Jones"], "2026-12", SOURCE, ingest.known_tags)
        self.assertEqual(ingest.upsert(papers, fixed, "2026-12-12"), "updated")
        self.assertEqual(len(papers[0]["sources"]), 1)
        self.assertEqual(papers[0]["first_public_date"], "2026-12-07")
        self.assertEqual(papers[0]["sources"][0]["url"], "https://www.nber.org/papers/w12345")
        self.assertEqual(ingest.upsert(papers, fixed, "2026-12-13"), "unchanged")

    def test_distinct_nber_ids_not_merged(self):
        papers = []
        for number in ("w12345", "w12346"):
            p = row(number, "An Example for NBER Deduplication", ["Alice Smith", "Bob Jones"], "2026-12-07", SOURCE, ingest.known_tags)
            self.assertEqual(ingest.upsert(papers, p, "2026-12-12"), "added")
        self.assertEqual(len(papers), 2)


if __name__ == "__main__":
    unittest.main()
