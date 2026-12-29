from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from src.clients.body_fetcher import BodyFetchResult
from src.clients.velog_client import (
    VelogClient,
    VelogClientError,
    VelogPayloadError,
    author_feed_url,
    post_path,
)
from src.common.text import extract_text_and_iframes

# Some author feeds contain stray backspaces in unrelated posts' CDATA.
INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
RSS_ITEM_MISSING = "post missing from author RSS"


def parse_author_feed(xml: str) -> dict[str, str]:
    cleaned = INVALID_XML_CHARS.sub("", xml)
    if "<!DOCTYPE" in cleaned:
        raise VelogPayloadError("unsupported RSS document type")
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        raise VelogPayloadError("invalid RSS XML") from None
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise VelogPayloadError("missing RSS channel")

    entries: dict[str, str] = {}
    for item in channel.findall("item"):
        path = post_path(item.findtext("link", ""))
        if path:
            # Ambiguous permalinks must never select an arbitrary entry.
            entries[path] = "" if path in entries else item.findtext("description", "")
    return entries


class VelogRssFetcher:
    """Read each author's public feed at most once per collection."""

    def __init__(self) -> None:
        self.client = VelogClient(retries=2)
        self.feeds: dict[str, dict[str, str]] = {}
        self.errors: dict[str, str] = {}

    def fetch_text(self, url: str) -> BodyFetchResult:
        path = post_path(url)
        if not path:
            return BodyFetchResult(url, url, "error", "", "invalid Velog post URL")
        username = path[2:].split("/", 1)[0]
        feed_url = author_feed_url(username)
        if username not in self.feeds and username not in self.errors:
            try:
                self.feeds[username] = parse_author_feed(
                    self.client.author_feed(username)
                )
            except (VelogClientError, VelogPayloadError) as exc:
                self.errors[username] = str(exc)
        if username in self.errors:
            return BodyFetchResult(url, feed_url, "error", "", self.errors[username])

        html = self.feeds[username].get(path)
        if html is None:
            return BodyFetchResult(url, feed_url, "error", "", RSS_ITEM_MISSING)
        try:
            text, _ = extract_text_and_iframes(html, url)
        except ValueError:
            return BodyFetchResult(url, feed_url, "error", "", "invalid RSS body HTML")
        if not text.strip():
            return BodyFetchResult(
                url, feed_url, "error", "", "empty or ambiguous RSS body"
            )
        return BodyFetchResult(url, feed_url, "ok", text)
