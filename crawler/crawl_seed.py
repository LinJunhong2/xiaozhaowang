#!/usr/bin/env python3
"""Seed crawler for the first five official campus sources plus Niuke.

This is intentionally conservative: it fetches public landing/list pages,
saves raw HTML, and emits a CSV inventory that later adapters can parse into
canonical jobs. It does not bypass login, CAPTCHA, or anti-bot controls.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "crawler" / "companies" / "seed_companies.json"
DEFAULT_RAW_DIR = ROOT / "data" / "raw"
DEFAULT_OUTPUT_DIR = ROOT / "data" / "output"

USER_AGENT = (
    "Mozilla/5.0 (compatible; XiaozhaowangCampusCrawler/0.1; "
    "+https://example.invalid/xiaozhaowang)"
)


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[str] = []
        self._in_title = False
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript"}:
            self._skip_depth += 1
        if tag == "title":
            self._in_title = True
        if tag == "a":
            for key, value in attrs:
                if key and key.lower() == "href" and value:
                    self.links.append(value.strip())

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript"} and self._skip_depth:
            self._skip_depth -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        cleaned = re.sub(r"\s+", " ", html.unescape(data)).strip()
        if not cleaned:
            return
        if self._in_title:
            self.title_parts.append(cleaned)
        self.text_parts.append(cleaned)

    @property
    def title(self) -> str:
        return " ".join(self.title_parts)[:200]

    @property
    def text(self) -> str:
        return "\n".join(self.text_parts)


@dataclass
class FetchResult:
    company_id: str
    company_name: str
    source_platform: str
    source_priority: int
    url: str
    fetched_at: str
    http_status: int | str
    content_hash: str
    raw_path: str
    title: str
    text_excerpt: str
    link_count: int
    error: str = ""


def load_companies(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def fetch_url(url: str, timeout: int) -> tuple[int, bytes, str]:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        body = exc.read() if exc.fp else b""
        return exc.code, body, "utf-8"
    except URLError as exc:
        raise RuntimeError(str(exc.reason)) from exc


def parse_html(payload: bytes, charset: str) -> tuple[str, str, int]:
    text = payload.decode(charset, errors="replace")
    parser = TextExtractor()
    parser.feed(text)
    excerpt = re.sub(r"\n{3,}", "\n\n", parser.text)[:2000]
    return parser.title, excerpt, len(parser.links)


def save_raw(raw_dir: Path, company_id: str, url: str, payload: bytes) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
    path = raw_dir / company_id / f"{digest}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def crawl(companies: Iterable[dict], raw_dir: Path, timeout: int, sleep_seconds: float) -> list[FetchResult]:
    results: list[FetchResult] = []
    for company in companies:
        for url in company["urls"]:
            fetched_at = datetime.now(timezone.utc).isoformat()
            try:
                status, payload, charset = fetch_url(url, timeout)
                content_hash = hashlib.sha256(payload).hexdigest()
                raw_path = save_raw(raw_dir, company["company_id"], url, payload)
                title, excerpt, link_count = parse_html(payload, charset)
                results.append(FetchResult(
                    company_id=company["company_id"],
                    company_name=company["company_name"],
                    source_platform=company["source_platform"],
                    source_priority=int(company["source_priority"]),
                    url=url,
                    fetched_at=fetched_at,
                    http_status=status,
                    content_hash=content_hash,
                    raw_path=str(raw_path.relative_to(ROOT)),
                    title=title,
                    text_excerpt=excerpt,
                    link_count=link_count,
                ))
            except Exception as exc:  # noqa: BLE001 - record crawl failures in inventory.
                results.append(FetchResult(
                    company_id=company["company_id"],
                    company_name=company["company_name"],
                    source_platform=company["source_platform"],
                    source_priority=int(company["source_priority"]),
                    url=url,
                    fetched_at=fetched_at,
                    http_status="ERROR",
                    content_hash="",
                    raw_path="",
                    title="",
                    text_excerpt="",
                    link_count=0,
                    error=str(exc),
                ))
            time.sleep(sleep_seconds)
    return results


def write_csv(results: list[FetchResult], output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = output_dir / f"seed_crawl_inventory_{stamp}.csv"
    fieldnames = list(FetchResult.__dataclass_fields__.keys())
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in results:
            writer.writerow(row.__dict__)
    return path


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--timeout", type=int, default=20)
    parser.add_argument("--sleep", type=float, default=1.0)
    args = parser.parse_args(argv)

    companies = load_companies(args.config)
    results = crawl(companies, args.raw_dir, args.timeout, args.sleep)
    output = write_csv(results, args.output_dir)
    ok = sum(1 for item in results if item.error == "" and str(item.http_status).startswith("2"))
    print(f"wrote {output.relative_to(ROOT)}")
    print(f"successful_2xx={ok} total={len(results)}")
    for item in results:
        print(f"{item.company_id}\t{item.http_status}\t{item.url}\t{item.title or item.error}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
