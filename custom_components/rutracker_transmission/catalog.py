"""Catalog candidates and tracker page, form, URL and cookie parsing."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

from .const import FORUM_NAMES, MOVIE_FORUMS, SERIES_FORUMS

MIN_SEARCH_TOKEN_LENGTH = 2
MIN_QUOTED_VALUE_LENGTH = 2


@dataclass(slots=True)
class Candidate:
    """One RuTracker.org search candidate."""

    topic_id: str
    title: str
    forum_id: int | None = None
    forum_name: str = ""
    url: str = ""
    size: str = ""
    seeders: int | None = None
    leechers: int | None = None
    updated: str = ""
    approved: bool | None = None
    magnet: str = ""
    source: str = ""
    score: float = 0.0
    downloadable: bool = True
    disabled_reason: str = ""

    @property
    def result_id(self) -> str:
        """Return the stable identifier used by the selection service."""
        return f"rt-{self.topic_id}"

    # Preserve the serializer's positional option for existing consumers.
    def as_dict(self, include_magnet: bool = False) -> dict[str, Any]:  # noqa: FBT001, FBT002
        """Serialize a search result, optionally including its magnet URI."""
        data: dict[str, Any] = {
            "id": self.result_id,
            "topic_id": self.topic_id,
            "title": self.title,
            "forum_id": self.forum_id,
            "forum_name": self.for_name,
            "url": self.url,
            "size": self.size,
            "seeders": self.seeders,
            "leechers": self.leechers,
            "updated": self.updated,
            "approved": self.approved,
            "source": self.source,
            "score": round(self.score, 2),
            "downloadable": self.downloadable,
            "disabled_reason": self.disabled_reason,
        }
        if include_magnet:
            data["magnet"] = self.magnet
        return data

    @property
    def for_name(self) -> str:
        """Return the supplied or configured forum display name."""
        if self.forum_name:
            return self.forum_name
        if self.forum_id is None:
            return ""
        return FORUM_NAMES.get(self.forum_id, f"Forum {self.forum_id}")


def _decode_http_body(body: bytes, content_type: str) -> str:
    encoding = "utf-8"
    if "charset=" in content_type:
        encoding = content_type.rsplit("charset=", 1)[1].split(";", 1)[0].strip()
    elif (
        b"windows-1251" in body[:1000].lower()
        or b"charset=cp1251" in body[:1000].lower()
    ):
        encoding = "cp1251"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _parse_topic_rows(text: str, forum_id: int | None, source: str) -> list[Candidate]:
    candidates: list[Candidate] = []
    seen: set[str] = set()
    for match in re.finditer(r'data-topic_id=["\'](?P<id>\d+)["\']', text):
        topic_id = match.group("id")
        if topic_id in seen:
            continue
        seen.add(topic_id)
        start = max(text.rfind("<tr", 0, match.start()), 0)
        end = text.find("</tr>", match.end())
        row = text[start : end if end > 0 else match.end() + 3000]
        title = _extract_title_from_row(row, topic_id)
        if not title:
            continue
        row_forum_id = (
            forum_id if forum_id is not None else _extract_forum_id_from_row(row)
        )
        candidates.append(
            Candidate(
                topic_id=topic_id,
                title=title,
                forum_id=row_forum_id,
                forum_name=(
                    FORUM_NAMES.get(row_forum_id, f"Forum {row_forum_id}")
                    if row_forum_id is not None
                    else ""
                ),
                url=f"https://rutracker.org/forum/viewtopic.php?t={topic_id}",
                size=_extract_size(row),
                seeders=_extract_count(row, "Seeders"),
                leechers=_extract_count(row, "Leechers"),
                approved="tor-approved" in row,
                source=source,
            )
        )
    return candidates


def _extract_forum_id_from_row(row: str) -> int | None:
    patterns = [
        r'href=["\'][^"\']*viewforum\.php\?f=(\d+)',
        r"\bf=(\d+)\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, row, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def _extract_title_from_row(row: str, topic_id: str) -> str:
    patterns = [
        r'<a[^>]+class=["\'][^"\']*(?:topictitle|tLink|torTopic)[^"\']*["\'][^>]*>(.*?)</a>',
        rf'<a[^>]+href=["\'][^"\']*viewtopic\.php\?t={re.escape(topic_id)}[^"\']*["\'][^>]*>(.*?)</a>',
    ]
    for pattern in patterns:
        matches = re.findall(pattern, row, flags=re.IGNORECASE | re.DOTALL)
        if matches:
            title = _strip_tags(matches[-1])
            if title:
                return title
    return ""


def _extract_size(row: str) -> str:
    match = re.search(
        r'<a[^>]+class=["\'][^"\']*dl-stub[^"\']*["\'][^>]*>(.*?)</a>',
        row,
        re.IGNORECASE | re.DOTALL,
    )
    if match:
        return _strip_tags(match.group(1))
    return ""


def _extract_magnet(text: str) -> str:
    match = re.search(r'magnet:\?xt=urn:btih:[^"\'<\s]+', text, re.IGNORECASE)
    if not match:
        return ""
    return html.unescape(match.group(0)).replace("&amp;", "&")


def _extract_count(text: str, label: str) -> int | None:
    patterns = [
        rf'title=["\']{re.escape(label)}["\'][^>]*>\s*([0-9]+)',
        r'class=["\'][^"\']*(?:seed|leech)[^"\']*["\'][^>]*>\s*([0-9]+)',
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def _strip_tags(value: str) -> str:
    value = re.sub(r"<wbr\s*/?>", "", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value).replace("\xa0", " ")
    return re.sub(r"\s+", " ", value).strip()


def _forum_ids(value: Any, media_type: str) -> list[int]:
    if value:
        if isinstance(value, str):
            return [int(part.strip()) for part in value.split(",") if part.strip()]
        return [int(item) for item in value]
    if media_type == "movies":
        return MOVIE_FORUMS
    if media_type == "both":
        return SERIES_FORUMS + MOVIE_FORUMS
    return SERIES_FORUMS


def _labels(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        if value.strip() in {"unknown", "unavailable", "none", "None"}:
            return []
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(item).strip() for item in value if str(item).strip()]


def _topic_id_from_url(url: str) -> str:
    match = re.search(r"[?&]t=(\d+)", url)
    return match.group(1) if match else ""


def _topic_id_from_text(value: str) -> str:
    match = re.search(r"/t/(\d+)", value)
    return match.group(1) if match else ""


def _tokens(value: str) -> list[str]:
    normalized = _norm(value)
    return [
        token for token in normalized.split() if len(token) >= MIN_SEARCH_TOKEN_LENGTH
    ]


def _norm(value: str) -> str:
    value = value.lower().replace("ё", "е")  # noqa: RUF001 (intentional Russian text)
    value = re.sub(r"[^0-9a-zа-я]+", " ", value, flags=re.IGNORECASE)  # noqa: RUF001 (intentional Russian text)
    return re.sub(r"\s+", " ", value).strip()


def _all_tokens_match(title: str, tokens: list[str]) -> bool:
    normalized = _norm(title)
    return all(token in normalized for token in tokens)


def _looks_like_requested_media(item: Candidate, media_type: str) -> bool:
    if media_type in ("both", "movies"):
        return True
    if item.forum_id in SERIES_FORUMS:
        return True
    normalized = _norm(item.title)
    return any(marker in normalized for marker in ["сезон", "серии", "сериал"])


def _html_attr(attrs: str, name: str) -> str:
    match = re.search(
        rf"\b{re.escape(name)}\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)",
        attrs,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    value = match.group(1).strip()
    if (
        len(value) >= MIN_QUOTED_VALUE_LENGTH
        and value[0] in {"'", '"'}
        and value[-1] == value[0]
    ):
        value = value[1:-1]
    return html.unescape(value)


def _form_inputs(text: str) -> dict[str, str]:
    data: dict[str, str] = {}
    for match in re.finditer(
        r"<input\b(?P<attrs>[^>]*)>", text, flags=re.IGNORECASE | re.DOTALL
    ):
        attrs = match.group("attrs")
        name = _html_attr(attrs, "name")
        if not name:
            continue
        data[name] = _html_attr(attrs, "value")
    return data


def _login_form_action(text: str, login_url: str) -> str:
    for match in re.finditer(
        r"<form\b(?P<attrs>[^>]*)>(?P<body>.*?)</form>",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        body = match.group("body")
        if "login_password" not in body and 'type="password"' not in body.lower():
            continue
        action = _html_attr(match.group("attrs"), "action")
        if action:
            return urljoin(login_url, html.unescape(action))
    return login_url


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _looks_like_login_page(text: str, final_url: str) -> bool:
    lowered = text.lower()
    if "login.php" in final_url and "password" in lowered:
        return True
    return (
        "login_password" in lowered
        and "login_username" in lowered
        and not any(marker in lowered for marker in ("logout", "login.php?logout"))
    )


def _looks_like_cloudflare_challenge(html: str) -> bool:
    lowered = html.lower()
    return (
        "just a moment..." in lowered
        or "cf-browser-verification" in lowered
        or "enable javascript and cookies to continue" in lowered
        or "/cdn-cgi/challenge-platform/" in lowered
    )


def _count_cookies(cookie_header: str) -> int:
    return sum(1 for part in cookie_header.split(";") if part.strip() and "=" in part)


def _parse_cookies_for_flaresolverr(cookie_header: str) -> list[dict[str, str]]:
    cookies: list[dict[str, str]] = []
    for part in cookie_header.split(";"):
        item = part.strip()
        if "=" not in item:
            continue
        name, value = item.split("=", 1)
        if name.strip():
            cookies.append({"name": name.strip(), "value": value.strip()})
    return cookies


def _cookie_header_from_flaresolverr(cookies: list[dict[str, Any]]) -> str:
    pairs = [
        f"{c['name']}={c['value']}"
        for c in cookies
        if c.get("name") and c.get("value") is not None
    ]
    return "; ".join(pairs)
