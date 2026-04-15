"""
Structured logging for outbound Google API calls (Geocoding, Places Text Search).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any


_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _ensure_stream_handler(logger: logging.Logger) -> None:
    """Uvicorn often sets root to WARNING; child INFO then never prints. Own handler fixes that."""
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
    logger.addHandler(handler)
    logger.propagate = False


def _place_row_summary(p: dict[str, Any]) -> dict[str, Any]:
    dn = p.get("displayName")
    name_txt = dn.get("text") if isinstance(dn, dict) else None
    return {
        "placeResourceName": (p.get("name") or p.get("id") or "")[:120],
        "displayName": (name_txt or "")[:200] or None,
    }


class ApiCallLogger:
    """Emits one JSON object per line for each HTTP response we care about."""

    def __init__(self, logger_name: str = "dpmaps.api") -> None:
        self._log = logging.getLogger(logger_name)
        level_name = (os.getenv("LOG_LEVEL") or "INFO").upper()
        level = getattr(logging, level_name, logging.INFO)
        self._log.setLevel(level)
        _ensure_stream_handler(self._log)

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        self._log.info("%s %s", event, json.dumps(payload, ensure_ascii=False, default=str))

    def geocode_response(self, zip5: str, http_status: int, data: dict[str, Any]) -> None:
        results = data.get("results") or []
        loc = None
        if results:
            loc = results[0].get("geometry", {}).get("location")
        self._emit(
            "geocode.response",
            {
                "zip": zip5,
                "httpStatus": http_status,
                "geocodeStatus": data.get("status"),
                "errorMessage": data.get("error_message"),
                "resultCount": len(results),
                "location": loc,
            },
        )

    def places_search_text_response(
        self,
        *,
        zip5: str,
        included_type: str,
        text_query: str,
        strict_type_filtering: bool,
        page_index: int,
        http_status: int,
        data: dict[str, Any] | None = None,
        response_text: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "zip": zip5,
            "includedType": included_type,
            "textQuery": text_query,
            "strictTypeFiltering": strict_type_filtering,
            "pageIndex": page_index,
            "httpStatus": http_status,
        }
        if data is not None:
            places = list(data.get("places") or [])
            payload["placeCount"] = len(places)
            tok = (data.get("nextPageToken") or "").strip()
            payload["hasNextPageToken"] = bool(tok)
            payload["places"] = [_place_row_summary(p) for p in places]
        if response_text is not None:
            payload["rawBodyPreview"] = response_text[:4000]
        self._emit("places.searchText.response", payload)


api_call_logger = ApiCallLogger()
