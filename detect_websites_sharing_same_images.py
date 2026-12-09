# SPDX-License-Identifier: GPL-3.0-only
"""Find hostnames sharing candidate image-prefix fingerprints in JSON archives."""
from __future__ import annotations

import argparse
import logging
from collections import defaultdict

from fingerprint_common import fingerprint_key, hostname, iter_records, LEGACY_VERSION


def extract_domain_from_url(url: str) -> str | None:
    """Use full DNS hostnames; local paths are not websites."""
    return hostname(url)


def load_hashes(*, source_pages=False, include_legacy=True, require_same_size=False):
    hash_to_domains = defaultdict(set)
    for _, record in iter_records():
        key = fingerprint_key(record)
        if not key or (not include_legacy and key[0] == LEGACY_VERSION):
            continue
        # Default to image-host attribution, as in the original script.
        # Source-page mode does not silently substitute the image host for old records.
        url = record.get("source_url") if source_pages else record.get("url")
        domain = extract_domain_from_url(url)
        if domain is None:
            continue
        if require_same_size:
            size = record.get("image_size")
            if type(size) is not int or size <= 0:
                continue
            key = (*key, size)
        hash_to_domains[key].add(domain)
    return hash_to_domains


def group_by_domain_sets(hash_to_domains):
    groups = defaultdict(list)
    for key, domains in hash_to_domains.items():
        if len(domains) > 1:
            # Keep corrected and unversioned legacy results visibly separate.
            groups[(key[0], frozenset(domains))].append(key)
    return groups


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-pages", action="store_true", help="Group by the input page's hostname; excludes old records without source_url")
    parser.add_argument("--strict", action="store_true", help="Exclude unversioned historical fingerprints")
    parser.add_argument("--same-size", action="store_true", help="Require the same reported file size in addition to the prefix digest")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    hashes = load_hashes(source_pages=args.source_pages, include_legacy=not args.strict,
                         require_same_size=args.same_size)
    grouped = group_by_domain_sets(hashes)
    print(f"\nFound {len(grouped)} hostname groups sharing candidate image prefixes.\n")
    for (version, domains), keys in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0][0], sorted(item[0][1]))):
        print("-" * 80)
        print(f"{len(keys)} matching fingerprint keys | {version}")
        if version == LEGACY_VERSION:
            print("Legacy evidence: actual hashed byte lengths are unknown.")
        for key in sorted(keys):
            print(f"image hash: {key[1]}" + (f" | size: {key[2]}" if len(key) == 3 else ""))
        print("Hostnames:")
        for domain in sorted(domains):
            print(domain)
    print("\nPartial fingerprints are candidate matches, not proof of complete image identity.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
