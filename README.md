# dpmaps

Find **dental providers** (general dentists plus **orthodontist**, **periodontist**, **prosthodontist**, **oral surgeon**) near one or more **US ZIP codes** using **Google Maps Platform** (Geocoding + **Places API (New)**). Your Google API key stays on the **backend** only.

## Behavior (MVP)

- **Dental specialties:** the backend runs **Places Text Search (New)** per specialty (`dentist`, `orthodontist`, `periodontist`, `prosthodontist`, `oral_surgeon`), then **groups** by place resource name. **Dentist** uses one strict paginated run. **Other specialties** use a strict run with that `includedType` first; if Google returns **HTTP 400** (unsupported type), a **second** paginated run uses `includedType: dentist`, the same text query, and **non-strict** type filtering. Merge labels (e.g. “Prosthodontist”) always follow the intended specialty row, not the fallback filter.
- **Radius:** you choose miles in the UI (default **5 mi**). The API sends meters; the **server caps the search radius at 10 miles** (`min(requested, 16093 m)`).
- **ZIP filter:** if Google returns a **parseable** 5-digit ZIP on a place, it must be one of the ZIPs you asked for. If the ZIP **cannot** be determined from the address payload, the place is **still returned** (`zipCode: null` in JSON) so it appears in the table.
- **Cap:** at most **500** place **groups** per search (grouped by Google place resource name; ZIP rules still apply per hit).
- **Google / pagination:** For each specialty, **`nextPageToken`** pagination applies (up to **20** places per page). The per-ZIP raw budget is **split across specialties**, so coverage per type is lower than a single-type-only search would allow. The **500**-place cap and per-ZIP budget still apply after merge and dedupe.

## Repo layout

| Path | Role |
|------|------|
| [`fe/`](fe/) | Vite + React + TypeScript SPA |
| [`be/`](be/) | FastAPI + `httpx` |

## Google Cloud

1. Project + billing.
2. Enable **Geocoding API** and **Places API (New)**.
3. API key (restrict to these APIs; for server-only use, prefer IP restriction or secret storage).

## Environment

**Backend** — copy `be/.env.example` to `be/.env`:

```bash
GOOGLE_MAPS_API_KEY=your_key_here
```

**Frontend** — optional `fe/.env.local` (see [`fe/.env.example`](fe/.env.example)):

- Leave **`VITE_API_URL` unset** for local dev: Vite **proxies** `/api` → `http://127.0.0.1:8000`.
- Set `VITE_API_URL` when the UI and API are on different origins (e.g. production).

## Run locally

**1. Backend** (terminal A):

```bash
cd be
python3 -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

**2. Frontend** (terminal B):

```bash
cd fe
npm install
npm run dev
```

Open **http://localhost:5173** (or the URL Vite prints).

## API

`POST /api/search`  
`Content-Type: application/json`

```json
{
  "zipCodes": ["90210", "10001"],
  "radiusMeters": 8047
}
```

- `zipCodes` (required): US ZIPs, 5-digit or ZIP+4.
- `radiusMeters` (optional): defaults to **8047** (~5 mi). **Effective** radius = `min(radiusMeters, 16093)` (~10 mi max).

**Response:**

```json
{
  "places": [
    {
      "rowId": "550e8400-e29b-41d4-a716-446655440000",
      "placeResourceName": "places/ChIJ...",
      "displayNames": ["Example Dental", "Example Dental — Ortho"],
      "placeTypes": ["Dentist", "Orthodontist"],
      "formattedAddress": "123 Main St, Beverly Hills, CA 90210, USA",
      "websiteUri": "https://example.com",
      "nationalPhoneNumber": "+1 310-555-0100",
      "zipCode": "90210"
    }
  ],
  "effectiveRadiusMeters": 8047,
  "requestedZipCodes": ["90210", "10001"]
}
```

`GET /api/health` — `{ "status": "ok" }`.

## Security

- Do **not** commit `be/.env`.
- Do **not** put `GOOGLE_MAPS_API_KEY` in any `VITE_*` variable (that would expose it in the browser).
