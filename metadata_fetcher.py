# SPDX-License-Identifier: GPL-3.0-only
"""Collect bounded image prefixes, metadata and candidate duplicate matches."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

import settings
from fingerprint_common import (HASH_FIELD, TAIL_FIELD, atomic_json, byte_sample,
                                fingerprint_key, hostname, http_url, is_onion,
                                iter_records, result_path, status_path)

LOG = logging.getLogger(__name__)
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)", re.ASCII | re.IGNORECASE)
UNSAT_RANGE = re.compile(r"bytes \*/(\d+)", re.ASCII | re.IGNORECASE)
REDIRECTS = {301, 302, 303, 307, 308}
HTML_TYPES = {"text/html", "application/xhtml+xml"}
ANCHOR_SIZE = 8


class FetchError(Exception):
    """Invalid or unsuccessful response; eligible for retry."""


class Skipped(Exception):
    """Resource was deliberately skipped under the configured policy."""


class ManualRedirectSession(requests.Session):
    def resolve_redirects(self, *args, **kwargs):
        # Requests normally prepares response.next even with allow_redirects=False,
        # which may consume a redirect body. Handle all redirects ourselves.
        return iter(())


def get_session_for_url(url: str) -> requests.Session:
    session = ManualRedirectSession()
    session.trust_env = settings.TRUST_ENV
    session.headers.update({"User-Agent": settings.USER_AGENT, "Accept-Encoding": "identity"})
    if is_onion(url):
        if not settings.PROXIES:
            session.close()
            raise FetchError("No proxy configured for onion URL")
        host = hostname(url)
        digest = hashlib.blake2b(host.encode(), digest_size=8).digest()
        proxy = settings.PROXIES[int.from_bytes(digest, "big") % len(settings.PROXIES)]
        if not proxy.get("http") or not proxy.get("https"):
            session.close()
            raise FetchError("Onion proxy must cover HTTP and HTTPS")
        session.proxies.update(proxy)
        session.trust_env = False  # never let environment settings override onion routing
    return session


@contextmanager
def request(url: str, *, range_request: bool = True):
    """Stream a response, close every hop, and re-evaluate routing on redirects."""
    current = http_url(url)
    visited = set()
    headers = {"Range": f"bytes=0-{settings.SAMPLE_SIZE - 1}"} if range_request else {}
    for _ in range(settings.MAX_REDIRECTS + 1):
        if current in visited:
            raise FetchError("Redirect loop")
        visited.add(current)
        with get_session_for_url(current) as session:
            with session.get(current, headers=headers, stream=True, allow_redirects=False,
                             timeout=(settings.CONNECT_TIMEOUT, settings.READ_TIMEOUT)) as response:
                if response.status_code not in REDIRECTS:
                    yield response
                    return
                location = response.headers.get("Location")
                if not location:
                    raise FetchError("Redirect without Location")
                target = http_url(urljoin(response.url, location))
                if is_onion(current) != is_onion(target) and not settings.ALLOW_CROSS_NETWORK_REDIRECTS:
                    raise FetchError("Cross-network redirect blocked")
                if current.startswith("https:") and target.startswith("http:"):
                    raise FetchError("HTTPS downgrade redirect blocked")
                current = target
    raise FetchError("Too many redirects")


def media_type(response) -> str:
    return response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


def content_length(response) -> int | None:
    value = response.headers.get("Content-Length")
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]+", value.strip(), re.ASCII):
        raise FetchError("Malformed Content-Length")
    return int(value)


def require_identity(response) -> None:
    if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
        raise FetchError("Non-identity Content-Encoding is unsupported")


def looks_like_image(data: bytes) -> bool:
    return (data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*"))
            or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
            or (data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1")))


def extract_metadata(data: bytes) -> dict:
    """Best-effort EXIF parsing from the bounded prefix; never decode pixels."""
    try:
        import exifread
        tags = exifread.process_file(io.BytesIO(data), details=False)
        if tags:
            tags.pop("JPEGThumbnail", None)
            tags.pop("TIFFThumbnail", None)
            return {str(k): str(v) for k, v in tags.items()}
    except ImportError:
        pass
    except Exception as exc:
        LOG.debug("ExifRead failed: %s", exc)
    try:
        from PIL import Image, ExifTags
        with Image.open(io.BytesIO(data)) as image:
            return {str(ExifTags.TAGS.get(k, k)): str(v) for k, v in image.getexif().items()}
    except Exception as exc:
        LOG.debug("Pillow EXIF fallback unavailable: %s", exc)
        return {}

def clean_etag(etag):
    if not etag:
        return None

    etag = etag.strip()

    if etag.startswith('W/"') and etag.endswith('"'):
        return "W/" + etag[3:-1]

    if etag.startswith('"') and etag.endswith('"'):
        return etag[1:-1]

    return etag

def build_metadata(url: str, total: int, prefix: bytes, *, etag=None,
                   source_url=None, final_url=None, content_type=None) -> dict:
    if len(prefix) != settings.SAMPLE_SIZE or total < settings.MIN_IMAGE_SIZE:
        raise FetchError("Invalid fingerprint input length")
    return {
        "url": url, "source_url": source_url or url, "final_url": final_url or url,
        "image_size": total, "etag": clean_etag(etag), "content_type": content_type,
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "exif": extract_metadata(prefix), HASH_FIELD: hashlib.sha256(prefix).hexdigest(),
        TAIL_FIELD: prefix[-settings.TAIL_SIZE:].hex(),
        "fingerprint_version": settings.FINGERPRINT_VERSION, "sample_size": len(prefix),
        "sample_offset": 0, "tail_offset": len(prefix) - settings.TAIL_SIZE,
    }

def clean_etag(etag):
    if not etag:
        return None

    etag = etag.strip()

    if etag.startswith('W/"') and etag.endswith('"'):
        return "W/" + etag[3:-1]

    if etag.startswith('"') and etag.endswith('"'):
        return etag[1:-1]

    return etag

def image_from_response(response, url: str, source_url: str):
    status = response.status_code
    if status == 416:
        match = UNSAT_RANGE.fullmatch(response.headers.get("Content-Range", "").strip())
        if match and int(match[1]) < settings.MIN_IMAGE_SIZE:
            raise Skipped("Image too small")
    if status != 206:
        # In particular, do NOT read a 200 response body for an image.
        if status == 200 and media_type(response).startswith("image/"):
            total = content_length(response)
            if total is not None and total < settings.MIN_IMAGE_SIZE:
                raise Skipped("Image too small")
        raise FetchError(f"Expected HTTP 206; got {status}")
    require_identity(response)
    match = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", "").strip())
    if not match:
        raise FetchError("Missing or invalid Content-Range")
    start, end, total = map(int, match.groups())
    if start != 0 or end < start or end >= total or end != min(settings.SAMPLE_SIZE, total) - 1:
        raise FetchError("Unexpected Content-Range")
    if total < settings.MIN_IMAGE_SIZE:
        raise Skipped("Image too small")
    length = content_length(response)
    if length is not None and length != settings.SAMPLE_SIZE:
        raise FetchError("Content-Length disagrees with requested range")
    kind = media_type(response)
    if kind and not kind.startswith("image/") and kind != "application/octet-stream":
        raise Skipped(f"Non-image media type: {kind}")
    prefix = response.raw.read(settings.SAMPLE_SIZE, decode_content=False)
    if len(prefix) != settings.SAMPLE_SIZE:
        raise FetchError("Truncated image prefix")
    if not kind.startswith("image/") and not looks_like_image(prefix):
        raise Skipped("Unrecognized image format")
    metadata = build_metadata(url, total, prefix, etag=response.headers.get("ETag"),
                              source_url=source_url, final_url=response.url, content_type=kind)
    return metadata, prefix


def fetch_img(url: str, source_url: str):
    with request(url) as response:
        return image_from_response(response, url, source_url)


def html_body(response) -> bytes:
    if response.status_code != 200 or media_type(response) not in HTML_TYPES:
        raise FetchError("Expected an HTML document (HTTP 200)")
    require_identity(response)
    length = content_length(response)
    if length is not None and length > settings.MAX_HTML_BYTES:
        raise FetchError("HTML exceeds configured size limit")
    data = response.raw.read(settings.MAX_HTML_BYTES + 1, decode_content=False)
    if len(data) > settings.MAX_HTML_BYTES:
        raise FetchError("HTML exceeds configured size limit")
    if length is not None and len(data) != length:
        raise FetchError("Truncated HTML")
    return data


def image_urls(data: bytes, page_url: str) -> list[str]:
    soup = BeautifulSoup(data, "html.parser")
    base = page_url
    tag = soup.find("base", href=True)
    if tag:
        try:
            base = http_url(urljoin(page_url, tag["href"]))
        except ValueError:
            pass
    urls = []
    seen = set()
    for tag in soup.find_all("img", src=True):
        try:
            url = http_url(urljoin(base, tag["src"].strip()))
            if is_onion(page_url) != is_onion(url) and not settings.ALLOW_CROSS_NETWORK_REDIRECTS:
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        if url not in seen:
            urls.append(url)
            seen.add(url)
        if len(urls) >= settings.MAX_IMG_PER_DOMAIN:
            break
    return urls


@dataclass(frozen=True)
class Entry:
    url: str
    source: str
    image_size: int | None


class MetadataIndex:
    """O(1) prefix lookup; anchor-indexed search for archived 128-byte samples."""
    def __init__(self):
        self.hashes = defaultdict(set)
        self.samples = defaultdict(lambda: defaultdict(set))
        self.lock = threading.Lock()

    def _add(self, metadata: dict, source: str):
        entry = Entry(metadata["url"], source, metadata.get("image_size") if isinstance(metadata.get("image_size"), int) else None)
        key = fingerprint_key(metadata)
        if key:
            self.hashes[key].add(entry)
        if settings.COMPARE_BYTE_SAMPLES:
            sample = byte_sample(metadata)
            if sample:
                self.samples[sample[:ANCHOR_SIZE]][sample].add(entry)
        return entry

    def load(self):
        count = 0
        for path, record in iter_records():
            self._add(record, str(path))
            count += 1
        LOG.info("Indexed %d archive records", count)

    def compare_and_add(self, metadata: dict, prefix: bytes, source: str):
        key = fingerprint_key(metadata)
        with self.lock:
            hashes = set(self.hashes.get(key, ())) if key else set()
            samples = set()
            if settings.COMPARE_BYTE_SAMPLES:
                for offset in range(len(prefix) - settings.TAIL_SIZE + 1):
                    bucket = self.samples.get(prefix[offset:offset + ANCHOR_SIZE])
                    if bucket:
                        samples.update(bucket.get(prefix[offset:offset + settings.TAIL_SIZE], ()))
            self._add(metadata, source)
        url = metadata["url"]
        for entry in sorted(hashes, key=lambda x: (x.url, x.source)):
            if entry.url != url:
                LOG.info("PREFIX MATCH %s <-> %s [size equal=%s; %s]", url, entry.url,
                         metadata.get("image_size") == entry.image_size, entry.source)
        for entry in sorted(samples - hashes, key=lambda x: (x.url, x.source)):
            if entry.url != url:
                LOG.info("BYTE-SAMPLE MATCH (heuristic) %s <-> %s [%s]", url, entry.url, entry.source)

    def report_existing(self):
        # Group once rather than comparing all pairs of records.
        for (version, digest), entries in sorted(self.hashes.items()):
            urls = sorted({entry.url for entry in entries})
            if len(urls) > 1:
                LOG.info("PREFIX MATCH [%s] %s: %s", version, digest, " | ".join(urls))
        if settings.COMPARE_BYTE_SAMPLES:
            for bucket in self.samples.values():
                for sample, entries in bucket.items():
                    urls = sorted({entry.url for entry in entries})
                    if len(urls) > 1:
                        LOG.info("EQUAL BYTE SAMPLE (heuristic) %s: %s", hashlib.sha256(sample).hexdigest(), " | ".join(urls))


def already_complete(url: str, force: bool) -> bool:
    if force:
        return False
    path = result_path(url)
    try:
        status = json.loads(status_path(path).read_text(encoding="utf-8"))
        return (path.is_file() and status.get("source_url") == url and status.get("state") == "complete"
                and status.get("fingerprint_version") == settings.FINGERPRINT_VERSION)
    except (OSError, ValueError, AttributeError):
        return False


def save_results(records, url: str, failures: list[str], skipped: list[str]):
    path = result_path(url)
    state = "partial" if failures else "complete"
    # Mark incomplete before replacing results. Preserve prior valid records on a partial retry.
    status = {"source_url": url, "state": "partial", "fingerprint_version": settings.FINGERPRINT_VERSION,
              "failures": failures, "skipped": skipped}
    atomic_json(status_path(path), status)
    if failures and path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(previous, list):
                merged = {r["url"]: r for r in previous if isinstance(r, dict) and fingerprint_key(r) and isinstance(r.get("url"), str)}
                merged.update({r["url"]: r for r in records})
                records = list(merged.values())
        except (OSError, ValueError):
            LOG.warning("Unable to merge previous partial results from %s", path)
    atomic_json(path, records)
    status["state"] = state
    atomic_json(status_path(path), status)
    LOG.info("%s: %s (%d fingerprints, %d failures, %d skipped)", state, url, len(records), len(failures), len(skipped))


def download_image_metadata(resource_url: str, index: MetadataIndex):
    records, failures, skipped = [], [], []
    source = str(result_path(resource_url))

    def collect(result):
        record, prefix = result
        index.compare_and_add(record, prefix, source)
        records.append(record)

    try:
        page = None
        with request(resource_url) as response:
            kind = media_type(response)
            if kind in HTML_TYPES and response.status_code in (200, 206):
                if not settings.HTML_PARSING:
                    raise Skipped("HTML parsing disabled")
                page_url = response.url
                if response.status_code == 200:
                    page = html_body(response)
            else:
                collect(image_from_response(response, resource_url, resource_url))
                page_url = None
        if page_url is not None:
            if page is None:
                with request(page_url, range_request=False) as response:
                    page = html_body(response)
                    page_url = response.url
            for url in image_urls(page, page_url):
                try:
                    collect(fetch_img(url, resource_url))
                except Skipped as exc:
                    skipped.append(f"{url}: {exc}")
                except Exception as exc:
                    failures.append(f"{url}: {exc}")
                    LOG.warning("Image failed: %s: %s", url, exc)
    except Skipped as exc:
        skipped.append(f"{resource_url}: {exc}")
    except Exception as exc:
        failures.append(f"{resource_url}: {exc}")
        LOG.warning("Resource failed: %s: %s", resource_url, exc)
    save_results(records, resource_url, failures, skipped)
    return not failures


def process_image_file(path: Path, index: MetadataIndex):
    url = str(path)
    try:
        with path.open("rb") as file:
            before = os.fstat(file.fileno())
            if before.st_size < settings.MIN_IMAGE_SIZE:
                raise Skipped("Image too small")
            prefix = file.read(settings.SAMPLE_SIZE)
            after = os.fstat(file.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise FetchError("File changed while reading")
        if not looks_like_image(prefix):
            raise Skipped("Unrecognized local image format")
        metadata = build_metadata(url, before.st_size, prefix)
        index.compare_and_add(metadata, prefix, str(result_path(url)))
        save_results([metadata], url, [], [])
        return True
    except Skipped as exc:
        save_results([], url, [], [str(exc)])
        return True
    except Exception as exc:
        LOG.warning("Local file failed: %s: %s", url, exc)
        return False


def read_urls_from_file(path: str) -> list[str]:
    urls = {}
    with open(path, encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                urls[http_url(line.split()[0])] = None
            except ValueError as exc:
                LOG.warning("Invalid URL at line %d: %s", number, exc)
    return list(urls)


def validate_settings():
    if settings.SAMPLE_SIZE != 10240 or settings.TAIL_SIZE != 128 or settings.MIN_IMAGE_SIZE <= settings.SAMPLE_SIZE:
        raise ValueError("Invalid fingerprint sizes: require 10240-byte prefix, 128-byte tail and larger minimum image size")
    if min(settings.MAX_THREADS, settings.MAX_IMG_PER_DOMAIN, settings.MAX_HTML_BYTES, settings.CONNECT_TIMEOUT, settings.READ_TIMEOUT) <= 0 or settings.MAX_REDIRECTS < 0:
        raise ValueError("Invalid network limits")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="Rescan even completed resources")
    parser.add_argument("--compare-only", action="store_true", help="Compare stored metadata, without network requests")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    validate_settings()
    index = MetadataIndex()
    index.load()
    if args.compare_only or settings.ONLY_COMPARE_EXISTING_DATA:
        index.report_existing()
        return 0
    force = args.force or settings.FORCE_RESCAN
    failures = 0
    if settings.TEST_IMAGES_FOLDER and Path(settings.TEST_IMAGES_FOLDER).is_dir():
        for path in sorted(Path(settings.TEST_IMAGES_FOLDER).rglob("*")):
            if path.is_file() and not already_complete(str(path), force):
                failures += not process_image_file(path, index)
    if settings.URL_FILE and Path(settings.URL_FILE).is_file():
        urls = [url for url in read_urls_from_file(settings.URL_FILE) if not already_complete(url, force)]

        total = len(urls)

        LOG.info("Starting scan of %d URLs", total)

        # One executor only. Each page's images are processed sequentially by its worker.
        with ThreadPoolExecutor(max_workers=settings.MAX_THREADS) as executor:
            futures = {executor.submit(download_image_metadata, url, index): url for url in urls}

            for completed, future in enumerate(as_completed(futures), start=1):
                try:
                    failures += not future.result()
                except Exception:
                    LOG.exception("Worker failed: %s", futures[future])
                    failures += 1

                LOG.info(
                    "Progress: %d/%d (%.2f%%) | Remaining: %d | Failures: %d",
                    completed,
                    total,
                    100 * completed / total,
                    total - completed,
                    failures
                )
    else:
        LOG.warning("URL file not found: %s", settings.URL_FILE)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
