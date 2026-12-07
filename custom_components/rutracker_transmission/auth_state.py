"""Secret-free session status classification, shared by the HA service and tests."""
from __future__ import annotations

from collections.abc import Mapping
import re


class TrackerAccessError(RuntimeError):
    """An access denial that must not trigger retries through other routes."""

    def __init__(self, access_status: str, message: str):
        super().__init__(message)
        self.access_status = access_status


def challenge_evidence(body: str = "", headers: Mapping[str, str] | None = None) -> str | None:
    """Identify an interstitial, not Cloudflare's background JavaScript detection.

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
    title = re.search(r"<title\b[^>]*>\s*Just a moment[.\s…]*</title>", body, re.I)
    markers = re.search(r"/cdn-cgi/challenge-platform/|cf-chl-|_cf_chl_opt", body, re.I)
    if title and markers:
        return "cloudflare_interstitial"
    return None


def classify_session(
    http_status: int | None, body: str = "", headers: Mapping[str, str] | None = None
) -> tuple[str, str]:
    if http_status is None:
        return "network_error", "Не удалось связаться с сервером."
    if challenge_evidence(body, headers):
        return "requires_user_verification", "RuTracker вернул страницу проверки Cloudflare. Вход не подтверждён."
    if http_status == 403:
        return "blocked", "RuTracker отклонил запрос (HTTP 403). Этот ответ не подтверждает причину отказа или правильность пароля."
    if http_status == 401:
        return "expired", "Сессия не принята сервером (HTTP 401)."
    if http_status != 200:
        return "unverified", f"Сервер вернул HTTP {http_status}; вход не подтверждён."
    if re.search(r"""login[.]php[?][^"'<> ]*logout|[?&]logout=(?:1|true)""", body, re.I):
        return "authenticated", "Сервер подтвердил вход."
    if re.search(r"login_password", body, re.I) and re.search(r"login_username", body, re.I):
        return "expired", "Сервер показывает форму входа; требуется авторизация."
    return "unverified", "Сервер ответил, но подтверждения входа нет."

def search_failure(tracker_errors: list[str], has_cookie: bool, result_count: int) -> tuple[str, str]:
    if result_count:
        return "done", f"Found {result_count} candidates."
    if tracker_errors and all("HTTP 403" in error for error in tracker_errors):
        return "error", "Поиск недоступен: сервер отклоняет запросы (HTTP 403). Это не означает, что результатов нет."
    if not has_cookie:
        return "error", "Сессия не сохранена. Поиск по каталогу недоступен."
    if tracker_errors:
        return "error", "Поиск по каталогу не завершён: сервер вернул ошибки."
    return "done", "Found 0 candidates."
