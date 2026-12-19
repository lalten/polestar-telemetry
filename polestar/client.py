"""Minimal Polestar Data Portal M2M client: cached token + telemetry GETs."""
import math
import os
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx
from dotenv import load_dotenv

TELEMETRY = (
    "battery", "odometer", "location", "availability",
    "exterior", "health", "parkingClimatization", "preCleaning",
)
CHARGING = ("targetSoc", "ampLimit", "chargeLocations", "globalChargeTimer", "parkingClimateTimer", "isAtChargeLocation")
DOMAINS = TELEMETRY + CHARGING
SCOPES = " ".join([f"pdp-telemetry/{d}" for d in TELEMETRY] + [f"pdp-charging/{d}" for d in CHARGING])
# Scope names are camelCase, URL paths are kebab-case (charging ones live under /charging/)
PATHS = {
    "parkingClimatization": "telemetry/parking-climatization", "preCleaning": "telemetry/pre-cleaning",
    "targetSoc": "charging/target-soc", "ampLimit": "charging/amp-limit",
    "chargeLocations": "charging/charge-locations", "globalChargeTimer": "charging/global-charge-timer",
    "parkingClimateTimer": "charging/parking-climate-timer", "isAtChargeLocation": "charging/is-at-charge-location",
}
VEHICLES_TTL = 86400  # 24 hours


def parse_retry_after(value, now=None):
    """Parse a Retry-After header (delay-seconds or HTTP-date) into seconds, or None if invalid."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        secs = float(text)
    except ValueError:
        pass
    else:
        return secs if math.isfinite(secs) and secs >= 0 else None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, dt.timestamp() - (time.time() if now is None else now))


DEFAULT_ENDPOINT = "https://pc-api.polestar.com/eu-north-1/data-portal/m2m/token"


class PolestarClient:
    def __init__(self, base_url=None, client_id=None, secret=None, http=None):
        load_dotenv()
        self.base = (base_url or os.environ.get("M2M_ENDPOINT") or DEFAULT_ENDPOINT).rstrip("/").removesuffix("/token")
        self.client_id = client_id or os.environ["APP_ID"]
        self.secret = secret or os.environ["SECRET"]
        self.account_id = os.environ.get("ACCOUNT_ID") or self.client_id
        self.http = http or httpx.Client(timeout=30)
        self._token = None
        self._expires = 0.0
        self._vehicles = None
        self._vehicles_expires = 0.0

    def _auth(self):
        if self._token and time.time() < self._expires - 60:
            return self._token
        r = self.http.post(
            f"{self.base}/token",
            json={"clientId": self.client_id, "clientSecret": self.secret, "scope": SCOPES},
        )
        r.raise_for_status()
        body = r.json()
        self._token = body["accessToken"]
        self._expires = time.time() + body["expiresIn"]
        return self._token

    def _get(self, path, retries=3):
        for attempt in range(retries):
            r = self.http.get(
                f"{self.base}{path}",
                headers={"Authorization": f"Bearer {self._auth()}", "x-client-id": self.account_id},
            )
            if r.status_code == 401 and attempt < retries - 1:
                self._token = None                      # expired or revoked early: fetch a new token and retry
                continue
            if r.status_code in (502, 503, 504) and attempt < retries - 1:
                wait = parse_retry_after(r.headers.get("Retry-After"))
                time.sleep(min(wait, 60) if wait is not None else 2**attempt)
                continue
            r.raise_for_status()
            return r.json()

    def vehicles(self):
        vin = os.environ.get("POLESTAR_VIN", "").strip()
        if vin:
            return {"data": [vin]}
        if self._vehicles is not None and time.time() < self._vehicles_expires:
            return self._vehicles
        res = self._get("/v1/vehicles")
        if isinstance(res, dict) and res.get("data"):
            self._vehicles = res
            self._vehicles_expires = time.time() + VEHICLES_TTL
        return res

    def telemetry(self, vin, domain):
        return self._get(f"/v1/vehicles/{vin}/{PATHS.get(domain, f'telemetry/{domain}')}")
