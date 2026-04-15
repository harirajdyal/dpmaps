"""
dpmaps API: dental providers (dentist + common specialties) near US ZIP(s)
via Google Geocoding + Places API (New).
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections import OrderedDict
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from api_logger import api_call_logger

load_dotenv()

GOOGLE_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
PLACES_SEARCH_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"

DEFAULT_RADIUS_M = 8047  # ~5 miles
MAX_RADIUS_M = 16093  # 10 miles (plan cap)
MAX_TOTAL_RESULTS = 500
PAGE_SIZE = 20  # Places API (New) max per request for searchText
# Google may require a short delay before nextPageToken is valid (legacy pattern).
PAGE_TOKEN_DELAY_SEC = 2.0
MAX_TEXT_SEARCH_PAGES = 55  # safety guard (~55 * 20 = 1100 max raw per ZIP)

# Text Search allows one includedType per request; we merge by place resource name.
# For every specialty except dentist: first a strict paginated run with that type; if Google
# returns HTTP 400 (unsupported includedType), one paginated fallback uses dentist + loose
# type filter with the same text query. Dentist uses only the first run.
SPECIALTY_SEARCHES: list[tuple[str, str]] = [
    ("dentist", "dentist"),
    ("orthodontist", "orthodontist"),
    ("periodontist", "periodontist"),
    ("prosthodontist", "prosthodontist"),
    ("oral_surgeon", "oral surgeon"),
]

# Human label for each specialty Text Search (used when merging hits into a group).
SPECIALTY_DISPLAY: dict[str, str] = {
    "dentist": "Dentist",
    "orthodontist": "Orthodontist",
    "periodontist": "Periodontist",
    "prosthodontist": "Prosthodontist",
    "oral_surgeon": "Oral surgeon",
}

US_ZIP_RE = re.compile(r"^(\d{5})(?:-\d{4})?$")
ZIP_IN_TEXT_RE = re.compile(r"\b(\d{5})(?:-\d{4})?\b")

# nextPageToken must be in the field mask or Text Search (New) omits it and pagination stops.
FIELD_MASK = (
    "places.name,places.displayName,places.formattedAddress,"
    "places.nationalPhoneNumber,places.websiteUri,places.addressComponents,nextPageToken"
)

app = FastAPI(title="dpmaps", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class SearchRequest(BaseModel):
    zipCodes: list[str] = Field(..., min_length=1)
    radiusMeters: int | None = Field(
        default=None,
        description="Search radius in meters; capped at 16093 (10 mi). Default 8047 (~5 mi).",
    )

    @field_validator("zipCodes")
    @classmethod
    def non_empty_strings(cls, v: list[str]) -> list[str]:
        out = [z.strip() for z in v if z and str(z).strip()]
        if not out:
            raise ValueError("At least one ZIP code is required")
        return out


class PlaceGroup(BaseModel):
    """One row per Google place resource; multiple display names / types merged from specialty runs."""

    rowId: str
    placeResourceName: str
    displayNames: list[str]
    placeTypes: list[str]
    formattedAddress: str | None = None
    websiteUri: str | None = None
    nationalPhoneNumber: str | None = None
    zipCode: str | None = None  # 5-digit from address, or null if unknown


class SearchResponse(BaseModel):
    places: list[PlaceGroup]
    effectiveRadiusMeters: int
    requestedZipCodes: list[str]


def normalize_zip(raw: str) -> str | None:
    s = raw.strip()
    m = US_ZIP_RE.match(s)
    if not m:
        return None
    return m.group(1)


def normalize_zip_list(zips: list[str]) -> tuple[list[str], list[str]]:
    """Returns (normalized_5digit_list, invalid_entries)."""
    good: list[str] = []
    bad: list[str] = []
    seen: set[str] = set()
    for z in zips:
        n = normalize_zip(z)
        if n is None:
            bad.append(z)
            continue
        if n not in seen:
            seen.add(n)
            good.append(n)
    return good, bad


def effective_radius_m(requested: int | None) -> int:
    r = requested if requested is not None else DEFAULT_RADIUS_M
    if r <= 0:
        r = DEFAULT_RADIUS_M
    return min(r, MAX_RADIUS_M)


def extract_zip_from_place(place: dict[str, Any]) -> str | None:
    for comp in place.get("addressComponents") or []:
        types = comp.get("types") or []
        if "postal_code" in types:
            txt = comp.get("shortText") or comp.get("longText") or ""
            n = normalize_zip(txt)
            if n:
                return n
    fa = place.get("formattedAddress") or ""
    m = ZIP_IN_TEXT_RE.search(fa)
    if m:
        return m.group(1)
    return None


def display_name(place: dict[str, Any]) -> str:
    dn = place.get("displayName") or {}
    if isinstance(dn, dict):
        return (dn.get("text") or "").strip()
    return ""


def place_resource_id(place: dict[str, Any]) -> str:
    return (place.get("name") or place.get("id") or "").strip()


def _merge_place_hit(
    aggregates: OrderedDict[str, dict[str, Any]],
    *,
    pid: str,
    place: dict[str, Any],
    type_label: str,
    parsed_zip: str | None,
    max_groups: int,
) -> None:
    """Merge one API place into aggregates keyed by place resource name."""
    label = display_name(place) or "(no name)"
    fa = place.get("formattedAddress")
    wu = place.get("websiteUri")
    phone = place.get("nationalPhoneNumber")

    if pid in aggregates:
        g = aggregates[pid]
        if label not in g["displayNames"]:
            g["displayNames"].append(label)
        if type_label not in g["placeTypes"]:
            g["placeTypes"].append(type_label)
        if not g.get("formattedAddress") and fa:
            g["formattedAddress"] = fa
        if not g.get("websiteUri") and wu:
            g["websiteUri"] = wu
        if not g.get("nationalPhoneNumber") and phone:
            g["nationalPhoneNumber"] = phone
        if g.get("zipCode") is None and parsed_zip is not None:
            g["zipCode"] = parsed_zip
        return

    if len(aggregates) >= max_groups:
        return

    aggregates[pid] = {
        "rowId": str(uuid.uuid4()),
        "placeResourceName": pid,
        "displayNames": [label],
        "placeTypes": [type_label],
        "formattedAddress": fa,
        "websiteUri": wu,
        "nationalPhoneNumber": phone,
        "zipCode": parsed_zip,
    }


async def geocode_zip(client: httpx.AsyncClient, api_key: str, zip5: str) -> tuple[float, float]:
    params = {"components": f"postal_code:{zip5}|country:US", "key": api_key}
    r = await client.get(GEOCODE_URL, params=params, timeout=30.0)
    data = r.json()
    api_call_logger.geocode_response(zip5, r.status_code, data if isinstance(data, dict) else {})
    r.raise_for_status()
    status = data.get("status")
    if status != "OK" or not data.get("results"):
        raise ValueError(f"Geocoding failed for ZIP {zip5}: {status} {data.get('error_message', '')}")
    loc = data["results"][0]["geometry"]["location"]
    return float(loc["lat"]), float(loc["lng"])


async def _search_text_places_one_config(
    client: httpx.AsyncClient,
    api_key: str,
    zip5: str,
    lat: float,
    lng: float,
    radius_m: int,
    included_type: str,
    text_query: str,
    max_raw_places: int,
    *,
    strict_type_filtering: bool,
) -> list[dict[str, Any]]:
    """
    One Text Search (New) config through pagination.
    Returns (places, invalid_included_type) where invalid_included_type is True only if the
    first request returned HTTP 400 (unknown / unsupported includedType for this method).
    """
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": FIELD_MASK,
    }
    base_body: dict[str, Any] = {
        "textQuery": text_query,
        "includedType": included_type,
        "strictTypeFiltering": strict_type_filtering,
        "pageSize": PAGE_SIZE,
        "rankPreference": "DISTANCE",
        "locationBias": {
            "circle": {
                "center": {"latitude": lat, "longitude": lng},
                "radius": float(radius_m),
            }
        },
        "languageCode": "en",
        "regionCode": "US",
    }

    collected: list[dict[str, Any]] = []
    page_token: str | None = None
    page_index = 0

    for _ in range(MAX_TEXT_SEARCH_PAGES):
        if len(collected) >= max_raw_places:
            break
        body = {**base_body}
        if page_token:
            body["pageToken"] = page_token

        r = await client.post(PLACES_SEARCH_TEXT_URL, json=body, headers=headers, timeout=45.0)

        if r.status_code != 200:
            api_call_logger.places_search_text_response(
                zip5=zip5,
                included_type=included_type,
                text_query=text_query,
                strict_type_filtering=strict_type_filtering,
                page_index=page_index,
                http_status=r.status_code,
                data=None,
                response_text=r.text,
            )
            raise ValueError(f"Places searchText failed: {r.status_code} {r.text}")
        data = r.json()
        data_dict = data if isinstance(data, dict) else {}
        api_call_logger.places_search_text_response(
            zip5=zip5,
            included_type=included_type,
            text_query=text_query,
            strict_type_filtering=strict_type_filtering,
            page_index=page_index,
            http_status=r.status_code,
            data=data_dict,
        )
        places = list(data_dict.get("places") or [])
        for p in places:
            if len(collected) >= max_raw_places:
                break
            collected.append(p)

        page_token = (data_dict.get("nextPageToken") or "").strip() or None
        page_index += 1
        if not page_token:
            break
        await asyncio.sleep(PAGE_TOKEN_DELAY_SEC)

    return collected

@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/search", response_model=SearchResponse)
async def search_places(req: SearchRequest) -> SearchResponse:
    if not GOOGLE_KEY:
        raise HTTPException(status_code=503, detail="GOOGLE_MAPS_API_KEY is not configured on the server")

    normalized, invalid = normalize_zip_list(req.zipCodes)
    if invalid and not normalized:
        raise HTTPException(
            status_code=422,
            detail=f"No valid US ZIP codes. Invalid: {invalid[:10]}",
        )

    allowed = set(normalized)
    radius_m = effective_radius_m(req.radiusMeters)

    aggregates: OrderedDict[str, dict[str, Any]] = OrderedDict()

    async with httpx.AsyncClient() as client:
        # Per ZIP: Text Search (New) with pagination; merge rows that share the same place resource.
        for zip5 in normalized:
            if len(aggregates) >= MAX_TOTAL_RESULTS:
                break
            try:
                lat, lng = await geocode_zip(client, GOOGLE_KEY, zip5)
            except ValueError:
                continue
            remaining = MAX_TOTAL_RESULTS - len(aggregates)
            # Split raw budget across specialty queries (one includedType per request).
            n_types = len(SPECIALTY_SEARCHES)
            total_raw_budget = min(1000, max(remaining * 2, PAGE_SIZE))
            per_type_budget = max(PAGE_SIZE, total_raw_budget // n_types)

            for  t in SPECIALTY_SEARCHES:
                text_query = t[1]
                if len(aggregates) >= MAX_TOTAL_RESULTS:
                    break
                try:

                    places = await _search_text_places_one_config(
                        client,
                        GOOGLE_KEY,
                        zip5,
                        lat,
                        lng,
                        radius_m,
                        included_type="dentist",
                        text_query=text_query,
                        max_raw_places=per_type_budget,
                        strict_type_filtering=False,
                    )
                except ValueError:
                    continue

                for p in places:
                    if len(aggregates) >= MAX_TOTAL_RESULTS and place_resource_id(p) not in aggregates:
                        break
                    pid = place_resource_id(p)
                    if not pid:
                        continue

                    parsed_zip = extract_zip_from_place(p)
                    if parsed_zip is not None and parsed_zip not in allowed:
                        continue

                    type_label = SPECIALTY_DISPLAY.get(
                        t[0],
                        t[1]
                    )
                    _merge_place_hit(
                        aggregates,
                        pid=pid,
                        place=p,
                        type_label=type_label,
                        parsed_zip=parsed_zip,
                        max_groups=MAX_TOTAL_RESULTS,
                    )

    groups = [PlaceGroup(**g) for g in aggregates.values()]

    return SearchResponse(
        places=groups,
        effectiveRadiusMeters=radius_m,
        requestedZipCodes=normalized,
    )
