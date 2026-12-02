"""Vendored fallback of the Hermes x_search helpers this plugin borrows.

The plugin prefers the live core module (``plugins.web.xai.x_search`` on Hermes after
2026-11-30, ``tools.x_search_tool`` before), so the schema, payload and parser track upstream.
This copy is used only when neither path exists or one lacks a seam, i.e. when a future core
refactor moves the code again. It keeps x_search working until the plugin catches up.

Source: hermes-agent ``plugins/web/xai/x_search.py`` at 90f5ed2c (2026-12-02). Only the
transport-independent pieces are copied; nothing here touches xAI credentials.
``tests/test_x_search_compat.py`` checks this copy against whichever core module is importable,
so drift shows up in CI rather than in a user's session.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

SOURCE = "vendored"  # core modules have no such attribute; lets callers report which one is live

DEFAULT_X_SEARCH_MODEL = "grok-4.5"
DEFAULT_X_SEARCH_TIMEOUT_SECONDS = 180
DEFAULT_X_SEARCH_RETRIES = 2
X_SEARCH_REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
MAX_HANDLES = 10


def _load_x_search_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config
        return load_config().get("x_search", {}) or {}
    except Exception:
        return {}


def _get_x_search_reasoning_effort() -> Optional[str]:
    raw_value = _load_x_search_config().get("reasoning_effort")
    effort = str(raw_value).strip().lower() if raw_value is not None else ""
    if effort and effort not in X_SEARCH_REASONING_EFFORTS:
        allowed = ", ".join(X_SEARCH_REASONING_EFFORTS)
        raise ValueError(f"x_search.reasoning_effort must be one of: {allowed} (got {raw_value!r})")
    return effort or None


def _get_x_search_int(key: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(_load_x_search_config().get(key, default)))
    except Exception:
        return default


def _normalize_handles(handles: Optional[list[str]], field_name: str) -> list[str]:
    cleaned = [h for h in (str(handle or "").strip().lstrip("@") for handle in handles or []) if h]
    if len(cleaned) > MAX_HANDLES:
        raise ValueError(f"{field_name} supports at most {MAX_HANDLES} handles")
    return cleaned


def _parse_iso_date(value: str, field_name: str) -> Optional[date]:
    raw = value.strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} must be YYYY-MM-DD (got {raw!r})") from exc


def _validate_date_range(from_date: str, to_date: str) -> None:
    parsed_from, parsed_to = _parse_iso_date(from_date, "from_date"), _parse_iso_date(to_date, "to_date")
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise ValueError(
            f"from_date ({parsed_from.isoformat()}) must be on or before to_date ({parsed_to.isoformat()})"
        )
    today_utc = datetime.now(timezone.utc).date()
    if parsed_from is not None and parsed_from > today_utc:
        raise ValueError(
            f"from_date ({parsed_from.isoformat()}) is in the future; "
            f"X Search only indexes past posts (today UTC is {today_utc.isoformat()})"
        )


def _message_contents(payload: dict[str, Any]):
    for item in payload.get("output", []) or []:
        if item.get("type") == "message":
            yield from item.get("content", []) or []


def _extract_response_text(payload: dict[str, Any]) -> str:
    output_text = str(payload.get("output_text") or "").strip()
    if output_text:
        return output_text
    contents = (c for c in _message_contents(payload) if c.get("type") in {"output_text", "text"})
    parts = (str(c.get("text") or "").strip() for c in contents)
    return "\n\n".join(p for p in parts if p).strip()


def _extract_inline_citations(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "url": a.get("url", ""), "title": a.get("title", ""),
            "start_index": a.get("start_index"), "end_index": a.get("end_index"),
        }
        for content in _message_contents(payload)
        for a in content.get("annotations", []) or []
        if a.get("type") == "url_citation"
    ]


def _http_error_message(exc: requests.HTTPError) -> str:
    response = getattr(exc, "response", None)
    if response is None:
        return str(exc)
    try:
        payload = response.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        text = str(getattr(response, "text", "") or "").strip()
        return text[:500] if text else str(exc)
    code = str(payload.get("code") or "").strip()
    message = str(payload.get("error") or "").strip() or str(payload)
    return (f"{code}: {message}" if code and code not in message else message) or str(exc)


def _post_with_retries(url: str, headers: dict[str, str], payload: dict[str, Any]) -> requests.Response:
    """POST with retries on 5xx / timeout / connection errors; re-raises the last failure."""
    timeout_seconds = _get_x_search_int("timeout_seconds", DEFAULT_X_SEARCH_TIMEOUT_SECONDS, 30)
    max_retries = _get_x_search_int("retries", DEFAULT_X_SEARCH_RETRIES, 0)
    for attempt in range(max_retries + 1):
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout_seconds)
            response.raise_for_status()
            return response
        except requests.HTTPError as e:
            status_code = getattr(getattr(e, "response", None), "status_code", None)
            if status_code is None or status_code < 500 or attempt >= max_retries:
                raise
            kind, detail = "upstream", _http_error_message(e)
        except (requests.ReadTimeout, requests.ConnectionError) as e:
            if attempt >= max_retries:
                raise
            kind, detail = "transient", e
        logger.warning("x_search %s failure on attempt %s/%s: %s", kind, attempt + 1, max_retries + 1, detail)
        time.sleep(min(5.0, 1.5 * (attempt + 1)))
    raise RuntimeError("x_search request did not return a response")


def _build_x_search_tool_def(
    allowed_x_handles, excluded_x_handles, from_date: str, to_date: str,
    enable_image_understanding: bool, enable_video_understanding: bool,
) -> tuple[dict[str, Any], list[str]]:
    """Return ``(tool_def, active_filters)``; raises ValueError on invalid filters."""
    allowed = _normalize_handles(allowed_x_handles, "allowed_x_handles")
    excluded = _normalize_handles(excluded_x_handles, "excluded_x_handles")
    if allowed and excluded:
        raise ValueError("allowed_x_handles and excluded_x_handles cannot be used together")
    _validate_date_range(from_date, to_date)

    tool_def: dict[str, Any] = {"type": "x_search"}
    active_filters: list[str] = []
    filters = (("allowed_x_handles", allowed), ("excluded_x_handles", excluded),
               ("from_date", from_date.strip()), ("to_date", to_date.strip()))
    for key, value in filters:
        if value:
            tool_def[key] = value
            active_filters.append(key)
    if enable_image_understanding:
        tool_def["enable_image_understanding"] = True
    if enable_video_understanding:
        tool_def["enable_video_understanding"] = True
    return tool_def, active_filters


X_SEARCH_SCHEMA = {
    "name": "x_search",
    "description": (
        "Search X (Twitter) posts, profiles and threads via xAI's built-in X Search. Read-only discovery only: use this for current "
        "discussion, reactions, or claims on public X rather than general web "
        "pages. Do not use it to post, reply, like, DM, upload media, delete, "
        "or inspect the user's authenticated X account — those require a "
        "separate authenticated X API surface outside this tool. Available "
        "when xAI credentials are configured (SuperGrok OAuth or XAI_API_KEY)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What to look up on X.",
            },
            "allowed_x_handles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of X handles to include exclusively (max 10).",
            },
            "excluded_x_handles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of X handles to exclude (max 10).",
            },
            "from_date": {
                "type": "string",
                "description": "Optional start date in YYYY-MM-DD format.",
            },
            "to_date": {
                "type": "string",
                "description": "Optional end date in YYYY-MM-DD format.",
            },
            "enable_image_understanding": {
                "type": "boolean",
                "description": "Whether xAI should analyze images attached to matching X posts.",
                "default": False,
            },
            "enable_video_understanding": {
                "type": "boolean",
                "description": "Whether xAI should analyze videos attached to matching X posts.",
                "default": False,
            },
        },
        "required": ["query"],
    },
}
