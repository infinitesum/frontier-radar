#!/usr/bin/env python3
"""Apply the reviewed NBER batch, or preview it (default; no network or writes)."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import json

import ingest
from nber_source import row, nber_ids


MANIFEST = ingest.BASE / "data/nber_backfills/2026-12-07.json"


def backfill(db, manifest, today):
    papers = db["papers"]
    source = {"id": "nber", "name": "NBER Working Papers"}
    counts = Counter()
    details = []
    expected = {p["paper"] for p in manifest["papers"]}
    if len(expected) != len(manifest["papers"]) or len(expected) != 25:
        raise ValueError("Expected 25 unique reviewed NBER numbers")
    for p in manifest["papers"]:
        record = row(p["paper"], p["title"], p["authors"], p["issue_date"], source, ingest.known_tags,
                     metadata_url="https://www.nber.org/papers/" + p["paper"],
                     release_date=manifest["release_date"], release_date_evidence=manifest["release_date_evidence"])
        match = ingest.find_match(papers, record)
        required_alias = p.get("existing_cepr_alias")
        if required_alias and (not match or required_alias not in match.get("aliases", [])):
            raise ValueError("Expected CEPR merge not found: " + required_alias)
        event = ingest.upsert(papers, record, today)
        counts[event] += 1
        details.append({"paper": p["paper"], "title": p["title"], "action": event, "existing_id": match.get("id") if match else None})
    for number in expected:
        if sum(number in nber_ids(p) for p in papers) != 1:
            raise ValueError("Missing or duplicate NBER ID: " + number)
    ids, aliases = set(), set()
    for p in papers:
        if not p.get("id") or p["id"] in ids:
            raise ValueError("Duplicate or missing record ID")
        ids.add(p["id"])
        for alias in p.get("aliases", []):
            if alias in aliases:
                raise ValueError("Duplicate alias: " + alias)
            aliases.add(alias)
    if counts["added"] or counts["updated"]:
        papers.sort(key=lambda p: (p.get("discovered_at", ""), p.get("first_public_date", "")), reverse=True)
    return counts, details


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Actually update data/papers.json; default is dry run")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    args = parser.parse_args()
    manifest = ingest.load(args.manifest, None)
    if not manifest:
        parser.error("Missing reviewed manifest")
    path = ingest.BASE / "data/papers.json"
    db = ingest.load(path, None)
    if db is None:
        parser.error("Missing existing papers.json")
    now = datetime.now(timezone.utc)
    counts, details = backfill(db, manifest, now.date().isoformat())
    # Preserve the historic runs file; the next regular ingestion logs its real results.
    if args.apply and (counts["added"] or counts["updated"]):
        db["updated_at"] = now.isoformat(timespec="seconds")
        db["snapshot"] = "nber-reviewed-backfill"
        ingest.atomic_json(path, db)
    print(json.dumps({"mode": "apply" if args.apply else "dry-run", "counts": dict(counts), "details": details}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
