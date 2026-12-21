"""Minimal Polestar Data Portal M2M client: cached token + telemetry GETs."""

import math
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import httpx
from dotenv import load_dotenv

from . import config

TELEMETRY = (
    "battery",
    "odometer",
    "location",
    "availability",
    "exterior",
    "health",
    "parkingClimatization",
    "preCleaning",
)
CHARGING = (
    "targetSoc",
    "ampLimit",
    "chargeLocations",
    "globalChargeTimer",
    "parkingClimateTimer",
    "isAtChargeLocation",
)
DOMAINS = TELEMETRY + CHARGING
SCOPES = " ".join([f"pdp-telemetry/{d}" for d in TELEMETRY] + [f"pdp-charging/{d}" for d in CHARGING])
# Scope names are camelCase, URL paths are kebab-case (charging ones live under /charging/)
PATHS = {
    "parkingClimatization": "telemetry/parking-climatization",
    "preCleaning": "telemetry/pre-cleaning",
    "targetSoc": "charging/target-soc",
    "ampLimit": "charging/amp-limit",
    "chargeLocations": "charging/charge-locations",
    "globalChargeTimer": "charging/global-charge-timer",
    "parkingClimateTimer": "charging/parking-climate-timer",
    "isAtChargeLocation": "charging/is-at-charge-location",
}
VEHICLES_TTL = 86400  # 24 hours


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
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
        dt = dt.replace(tzinfo=UTC)
    return max(0.0, dt.timestamp() - (time.time() if now is None else now))


DEFAULT_ENDPOINT = config.DEFAULT_M2M_ENDPOINT


class Client(Protocol):
    """What the poll loop needs: PolestarClient, or a fake in tests."""

    def vehicles(self) -> dict[str, Any]: ...

    def telemetry(self, vin: str, domain: str) -> dict[str, Any]: ...


class PolestarClient:
    def __init__(
        self,
        base_url: str | None = None,
        client_id: str | None = None,
        secret: str | None = None,
        http: httpx.Client | None = None,
        account_id: str | None = None,
        cfg: config.Config | None = None,
        allow_unconfigured: bool = False,
    ) -> None:
        load_dotenv()
        pcfg = (cfg if cfg is not None else config.load())["polestar"]
        self._explicit = {
            "base_url": base_url,
            "client_id": client_id,
            "secret": secret,
            "account_id": account_id,
        }
        self.base = (base_url or pcfg["m2m_endpoint"] or DEFAULT_ENDPOINT).rstrip("/").removesuffix("/token")
        self.client_id = client_id or pcfg["app_id"]
        self.secret = secret or pcfg["secret"]
        if not allow_unconfigured and (not self.client_id or not self.secret):
            raise ValueError(
                "missing Polestar API credentials: set POLESTAR_APP_ID and POLESTAR_SECRET "
                "(or [polestar] app_id and secret in config.toml)"
            )
        self.account_id = account_id or pcfg["account_id"] or self.client_id
        self.http = http or httpx.Client(timeout=30)
        self._token: str | None = None
        self._expires = 0.0
        self._vehicles: dict[str, Any] | None = None
        self._vehicles_expires = 0.0

    @property
    def configured(self) -> bool:
        """True when both client_id and secret are present."""
        return bool(self.client_id and self.secret)

    def sync_config(self, pcfg: dict[str, Any]) -> bool:
        """Refresh credentials/endpoint from config; clears cached token and vehicles on change."""
        new_base = (
            (self._explicit["base_url"] or pcfg["m2m_endpoint"] or DEFAULT_ENDPOINT).rstrip("/").removesuffix("/token")
        )
        new_client_id = self._explicit["client_id"] or pcfg["app_id"]
        new_secret = self._explicit["secret"] or pcfg["secret"]
        new_account_id = self._explicit["account_id"] or pcfg["account_id"] or new_client_id
        if (new_base, new_client_id, new_secret, new_account_id) != (
            self.base,
            self.client_id,
            self.secret,
            self.account_id,
        ):
            self.base = new_base
            self.client_id = new_client_id
            self.secret = new_secret
            self.account_id = new_account_id
            self._token = None
            self._expires = 0.0
            self._vehicles = None
            self._vehicles_expires = 0.0
            return True
        return False

    def _auth(self) -> str:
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

    def _get(self, path: str, retries: int = 3) -> Any:
        for attempt in range(retries):
            r = self.http.get(
                f"{self.base}{path}",
                headers={"Authorization": f"Bearer {self._auth()}", "x-client-id": self.account_id},
            )
            if r.status_code == 401 and attempt < retries - 1:
                self._token = None  # expired or revoked early: fetch a new token and retry
                continue
            if r.status_code in (502, 503, 504) and attempt < retries - 1:
                wait = parse_retry_after(r.headers.get("Retry-After"))
                time.sleep(min(wait, 60) if wait is not None else 2**attempt)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("Polestar API was not called: retries must be at least 1")

    def vehicles(self) -> dict[str, Any]:
        vin = config.load()["vin"]
        if vin:
            return {"data": [vin]}
        if self._vehicles is not None and time.time() < self._vehicles_expires:
            return self._vehicles
        res = self._get("/v1/vehicles")
        if isinstance(res, dict) and res.get("data"):
            self._vehicles = res
            self._vehicles_expires = time.time() + VEHICLES_TTL
        return res

    def telemetry(self, vin: str, domain: str) -> dict[str, Any]:
        return self._get(f"/v1/vehicles/{vin}/{PATHS.get(domain, f'telemetry/{domain}')}")
