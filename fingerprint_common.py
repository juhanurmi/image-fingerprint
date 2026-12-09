# SPDX-License-Identifier: GPL-3.0-only
"""Shared archive handling, identity validation and atomic JSON writes."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urldefrag

import settings

LOG = logging.getLogger(__name__)
HASH_FIELD = "sha256_first_10240_bytes"
TAIL_FIELD = "random_128_bytes_sample_start"  # historical field name
LEGACY_VERSION = "legacy-unknown-prefix-length"
HEX_HASH = re.compile(r"[0-9a-fA-F]{64}\Z")
HEX_TAIL = re.compile(r"[0-9a-fA-F]{256}\Z")


def http_url(value: str) -> str:
    """Validate the URL and remove fragments without changing its path/query."""
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Invalid URL")
    value = urldefrag(value.strip())[0]
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Expected an HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL credentials are not supported")
    _ = parsed.port  # validate port
    return value


def hostname(value: str) -> str | None:
    try:
        parsed = urlsplit(http_url(value))
        host = parsed.hostname.lower().rstrip(".")
        return host.encode("idna").decode("ascii") if host else None
    except (ValueError, UnicodeError, AttributeError):
        return None


def is_onion(url: str) -> bool:
    return (hostname(url) or "").endswith(".onion")


def record_files():
    seen = set()
    for folder in [settings.DATA_FOLDER, *settings.ARCHIVE]:
        for path in sorted(Path(folder).rglob("*.json")):
            if path.name.endswith(".status.json"):
                continue
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                yield path


def iter_records():
    for path in record_files():
        try:
            with path.open(encoding="utf-8") as file:
                records = json.load(file)
            if isinstance(records, dict):
                records = [records]
            if not isinstance(records, list):
                raise ValueError("Expected a list or object")
            for record in records:
                if isinstance(record, dict) and isinstance(record.get("url"), str) and record["url"]:
                    yield path, record
                else:
                    LOG.warning("Ignoring invalid record in %s", path)
        except (OSError, ValueError, UnicodeError) as exc:
            LOG.warning("Cannot read %s: %s", path, exc)


def fingerprint_key(record: dict) -> tuple[str, str] | None:
    digest = record.get(HASH_FIELD)
    if not isinstance(digest, str) or not HEX_HASH.fullmatch(digest):
        return None
    version = record.get("fingerprint_version")
    if version is None:
        if not settings.COMPARE_LEGACY_HASHES:
            return None
        version = LEGACY_VERSION
    elif version != settings.FINGERPRINT_VERSION or record.get("sample_size") != settings.SAMPLE_SIZE:
        return None  # do not silently compare unknown algorithms
    return version, digest.lower()


def byte_sample(record: dict) -> bytes | None:
    raw = record.get(TAIL_FIELD)
    if not isinstance(raw, str) or not HEX_TAIL.fullmatch(raw):
        return None
    sample = bytes.fromhex(raw)
    # Reject almost-all-zero padding and repeated constant sequences.
    if sample.count(0) / len(sample) >= 0.9 or len(set(sample)) < 4:
        return None
    return sample


def result_path(value: str) -> Path:
    host = hostname(value)
    folder = host if host else "local"
    # Prevent filesystem traversal and invalid filename components (e.g. IPv6 colons).
    folder = re.sub(r"[^a-zA-Z0-9._-]", "_", folder)
    if folder in ("", ".", ".."):
        folder = "local"
    if len(folder) > 180:
        folder = hashlib.sha256(folder.encode()).hexdigest()
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return Path(settings.DATA_FOLDER) / folder / f"{digest}.json"


def status_path(path: Path) -> Path:
    return path.with_suffix(".status.json")


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".tmp-", suffix=".part", delete=False) as file:
            temporary = Path(file.name)
            json.dump(value, file, indent=2, ensure_ascii=False, allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
