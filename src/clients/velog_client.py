from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Iterator
from datetime import datetime
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

CACHE_API = "https://cache.velcdn.com/api"
RSS_ROOT = "https://v3.velog.io/rss/@"
PAGE_SIZE = 20
TABS = ("trending_week", "curated")
CHALLENGE_TITLE = re.compile(
    r"<title[^>]*>\s*Verify you are human\s*·\s*Velog\s*</title>", re.IGNORECASE
)


def _is_challenge(text: str) -> bool:
    prefix = text[:16384].lstrip()
    return prefix.startswith("<") and CHALLENGE_TITLE.search(prefix) is not None


def author_feed_url(username: str) -> str:
    return RSS_ROOT + quote(username, safe="")


class VelogClientError(RuntimeError):
    pass


class VelogChallengeError(VelogClientError):
    def __init__(self, tab: str, status: int) -> None:
        super().__init__(f"Velog {tab} HTTP {status}: human verification required")


class VelogPayloadError(ValueError):
    pass


class VelogClient:
    def __init__(
        self, *, timeout: int = 20, retries: int = 3, max_bytes: int = 5_000_000
    ) -> None:
        self.timeout = timeout
        self.retries = retries
        self.max_bytes = max_bytes

    def fetch_posts(self, tab: str, *, limit: int) -> list[dict[str, object]]:
        if tab not in TABS or limit < 1:
            raise ValueError("invalid Velog tab or limit")
        excluded = set()
        if tab == "trending_week":
            for ad in self._rows("sponsored-feeds", tab):
                if not isinstance(ad, dict) or not isinstance(ad.get("link"), str):
                    raise VelogPayloadError("invalid Velog sponsor data")
                path = post_path(ad["link"])
                if path:
                    excluded.add(path)

        rows = self._pages(tab, limit)
        records = parse_velog_posts(rows, tab=tab, limit=limit, excluded=excluded)
        if len(records) < limit:
            raise VelogPayloadError(
                f"Velog {tab}: only {len(records)}/{limit} valid posts"
            )
        return records

    def _pages(self, tab: str, limit: int) -> Iterator[object]:
        # The next page is needed only when ads, duplicates or invalid rows leave gaps.
        offset = 0
        cursor = None
        for _ in range((limit + PAGE_SIZE - 1) // PAGE_SIZE + 1):
            if tab == "trending_week":
                path = (
                    f"trending-posts?timeframe=week&limit={PAGE_SIZE}&offset={offset}"
                )
            else:
                path = "curated-posts"
                if cursor:
                    path += "?" + urlencode({"cursor": cursor})
            rows = self._rows(path, tab)
            yield from rows
            if not rows:
                return
            if tab == "trending_week":
                offset += len(rows)
            else:
                last = rows[-1].get("id") if isinstance(rows[-1], dict) else None
                if not isinstance(last, str) or not last or last == cursor:
                    return
                cursor = last

    def _rows(self, path: str, tab: str) -> list[object]:
        text = self._request(f"{CACHE_API}/{path}", tab, "application/json")
        if _is_challenge(text):
            raise VelogChallengeError(tab, 200)
        try:
            rows = json.loads(text)
        except json.JSONDecodeError:
            raise VelogPayloadError(f"invalid Velog {tab} JSON") from None
        if not isinstance(rows, list):
            raise VelogPayloadError(f"expected a list for Velog {tab}")
        return rows

    def author_feed(self, username: str) -> str:
        return self._request(
            author_feed_url(username), "rss", "application/rss+xml, text/xml"
        )

    def _request(self, url: str, tab: str, accept: str) -> str:
        last_error: Exception | None = None
        for attempt in range(self.retries):
            try:
                request = Request(
                    url,
                    headers={
                        "User-Agent": "naver-velog-blog-agent/0.2 (+https://github.com/)",
                        "Accept": accept,
                    },
                )
                with urlopen(request, timeout=self.timeout) as response:
                    raw = response.read(self.max_bytes + 1)
                    if len(raw) > self.max_bytes:
                        raise VelogClientError(
                            f"Velog response exceeded {self.max_bytes} bytes"
                        )
                    return raw.decode("utf-8-sig")
            except HTTPError as exc:
                with exc:
                    if exc.code == 403 and _is_challenge(
                        exc.read(16384).decode("utf-8", errors="replace")
                    ):
                        raise VelogChallengeError(tab, exc.code) from None
                last_error = exc
                if 400 <= exc.code < 500 and exc.code not in {408, 429}:
                    break
            except (OSError, HTTPException, UnicodeDecodeError) as exc:
                last_error = exc
            if attempt < self.retries - 1:
                time.sleep(2**attempt)
        reason = (
            f"HTTP {last_error.code}"
            if isinstance(last_error, HTTPError)
            else type(last_error).__name__
        )
        raise VelogClientError(f"failed to fetch public Velog {tab}: {reason}")


def post_path(url: str) -> str | None:
    """Compare decoded public permalinks, never fetch a URL supplied by a feed."""
    try:
        parsed = urlsplit(url)
        path = unquote(parsed.path, errors="strict").removesuffix("/")
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc != "velog.io":
        return None
    if not re.fullmatch(r"/@[^/\x00-\x1f]+/[^/\x00-\x1f]+", path) or path.endswith(
        ("/.", "/..")
    ):
        return None
    return path


def parse_velog_posts(
    rows: Iterable[object],
    *,
    tab: str,
    limit: int = 20,
    excluded: set[str] | None = None,
) -> list[dict[str, object]]:
    """Keep feed order and assign ranks after public-post validation and deduplication."""
    if tab not in TABS or limit < 1:
        raise ValueError("invalid Velog tab or limit")
    records: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    seen_paths = set(excluded or ())
    for candidate in rows:
        if not isinstance(candidate, dict):
            continue
        record = _public_post_record(candidate, tab=tab, rank=len(records) + 1)
        if record is None:
            continue
        post_id = str(record["id"])
        path = post_path(str(record["canonical_url"]))
        if not path or post_id in seen_ids or path in seen_paths:
            continue
        records.append(record)
        seen_ids.add(post_id)
        seen_paths.add(path)
        if len(records) >= limit:
            break
    if not records:
        raise VelogPayloadError(f"no valid public posts found in Velog {tab} payload")
    return records


def _public_post_record(
    candidate: dict[str, Any],
    *,
    tab: str,
    rank: int,
) -> dict[str, object] | None:
    if candidate.get("is_private") or candidate.get("isPrivate"):
        return None
    user = candidate.get("user")
    if not isinstance(user, dict):
        return None

    required = {
        "id": candidate.get("id"),
        "title": candidate.get("title"),
        "url_slug": candidate.get("url_slug") or candidate.get("urlSlug"),
        "released_at": candidate.get("released_at") or candidate.get("releasedAt"),
        "username": user.get("username"),
    }
    if any(
        not isinstance(value, str) or not value.strip() for value in required.values()
    ):
        return None

    released_at = str(required["released_at"])
    try:
        postdate = datetime.fromisoformat(released_at).strftime("%Y%m%d")
    except ValueError:
        return None

    username = str(required["username"]).strip()
    slug = str(required["url_slug"]).strip()
    canonical_url = (
        f"https://velog.io/@{quote(username, safe='')}/{quote(slug, safe='-._~')}"
    )
    return {
        "id": str(required["id"]).strip(),
        "tab": tab,
        "rank": rank,
        "canonical_url": canonical_url,
        "title_clean": str(required["title"]).strip(),
        "description_clean": str(
            candidate.get("short_description")
            or candidate.get("shortDescription")
            or ""
        ).strip(),
        "author_name": username,
        "author_url": f"https://velog.io/@{quote(username, safe='')}",
        "postdate": postdate,
        "released_at": released_at,
        "likes": _non_negative_int(candidate.get("likes")),
        "comments_count": _non_negative_int(
            candidate.get(
                "comments",
                candidate.get("commentsCount", candidate.get("comments_count")),
            )
        ),
    }


def _non_negative_int(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0
