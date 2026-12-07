"""Secret-free session status classification, shared by the HA service and tests."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from collections.abc import Mapping


class TrackerAccessError(RuntimeError):
    """An access denial that must not trigger retries through other routes."""

    def __init__(self, access_status: str, message: str) -> None:
        """Store the public access status with the safe error message."""
        super().__init__(message)
        self.access_status = access_status


def challenge_evidence(
    body: str = "", headers: Mapping[str, str] | None = None
) -> str | None:
    """
    Identify an interstitial, not Cloudflare's background JavaScript detection.

    Cloudflare documents ``cf-mitigated: challenge`` as its Challenge Page signal.
    A challenge-platform script alone can also appear on normal authenticated pages.
    The HTML fallback therefore requires both an interstitial title and its markers.
    Only fixed labels leave this function; response content and headers stay private.
    """
    if any(
        key.lower() == "cf-mitigated" and value.strip().lower() == "challenge"
        for key, value in (headers or {}).items()
    ):
        return "cf_mitigated_header"
    title = re.search(
        r"<title\b[^>]*>\s*Just a moment[.\s…]*</title>", body, re.IGNORECASE
    )
    markers = re.search(
        r"/cdn-cgi/challenge-platform/|cf-chl-|_cf_chl_opt", body, re.IGNORECASE
    )
    if title and markers:
        return "cloudflare_interstitial"
    return None


def _logout_destination(value: str) -> bool:
    """Recognize the logout action only in a navigation or form URL."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme not in {"", "http", "https"}:
        return False
    if parsed.path and parsed.path.rsplit("/", 1)[-1].lower() != "login.php":
        return False
    return any(
        key.lower() == "logout"
        and any(item.lower() in {"1", "true"} for item in values)
        for key, values in parse_qs(parsed.query).items()
    )


class _SessionControls(HTMLParser):
    """Collect actual login inputs and logout controls, excluding page text."""

    def __init__(self) -> None:
        """Initialize the bounded evidence retained from the response."""
        super().__init__(convert_charrefs=True)
        self.login_inputs: set[str] = set()
        self.logout = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Inspect control attributes without keeping private field values."""
        attributes: dict[str, str] = {}
        for name, value in attrs:
            attributes.setdefault(name, value or "")
        if tag == "input" and attributes.get("name", "").lower() in {
            "login_username",
            "login_password",
        }:
            self.login_inputs.add(attributes["name"].lower())
        destination = {
            "a": "href",
            "area": "href",
            "form": "action",
            "button": "formaction",
            "input": "formaction",
        }.get(tag)
        if destination and _logout_destination(attributes.get(destination, "")):
            self.logout = True


# Each outcome has a distinct user-facing status and is kept as a guard clause.
def classify_session(  # noqa: PLR0911
    http_status: int | None, body: str = "", headers: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """Classify the response without exposing its private content."""
    if http_status is None:
        return "network_error", "Не удалось связаться с сервером."  # noqa: RUF001 (Russian UI)
    if challenge_evidence(body, headers):
        return (
            "requires_user_verification",
            "RuTracker вернул страницу проверки Cloudflare. Вход не подтверждён.",
        )
    if http_status == HTTPStatus.FORBIDDEN:
        return (
            "blocked",
            "RuTracker отклонил запрос (HTTP 403). "
            "Этот ответ не подтверждает причину отказа или правильность пароля.",
        )
    if http_status == HTTPStatus.UNAUTHORIZED:
        return "expired", "Сессия не принята сервером (HTTP 401)."
    if http_status != HTTPStatus.OK:
        return "unverified", f"Сервер вернул HTTP {http_status}; вход не подтверждён."
    controls = _SessionControls()
    controls.feed(body)
    controls.close()
    if controls.login_inputs == {"login_username", "login_password"}:
        return "expired", "Сервер показывает форму входа; требуется авторизация."
    if controls.logout:
        return "authenticated", "Сервер подтвердил вход."
    return "unverified", "Сервер ответил, но подтверждения входа нет."


def search_failure(
    tracker_errors: list[str],
    has_cookie: bool,  # noqa: FBT001 (shared positional API)
    result_count: int,
) -> tuple[str, str]:
    """Return the public search state without mistaking access errors for no hits."""
    if result_count:
        return "done", f"Found {result_count} candidates."
    if tracker_errors and all("HTTP 403" in error for error in tracker_errors):
        return (
            "error",
            "Поиск недоступен: сервер отклоняет запросы (HTTP 403). "
            "Это не означает, что результатов нет.",
        )
    if not has_cookie:
        return "error", "Сессия не сохранена. Поиск по каталогу недоступен."
    if tracker_errors:
        return "error", "Поиск по каталогу не завершён: сервер вернул ошибки."
    return "done", "Found 0 candidates."
