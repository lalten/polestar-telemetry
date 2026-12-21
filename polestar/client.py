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
        self.http = http or httpx.Client(timeout=30)
        self._apply(*self._resolve(pcfg))
        if not allow_unconfigured and (not self.client_id or not self.secret):
            raise ValueError(
                "missing Polestar API credentials: set POLESTAR_APP_ID and POLESTAR_SECRET "
                "(or [polestar] app_id and secret in config.toml)"
            )

    def _resolve(self, pcfg: dict[str, Any]) -> tuple[str, Any, Any, Any]:
        """(base, client_id, secret, account_id): constructor arguments win over config."""
        ex = self._explicit
        base = (ex["base_url"] or pcfg["m2m_endpoint"] or config.DEFAULT_M2M_ENDPOINT).rstrip("/")
        client_id = ex["client_id"] or pcfg["app_id"]
        account_id = ex["account_id"] or pcfg["account_id"] or client_id
        return base.removesuffix("/token"), client_id, ex["secret"] or pcfg["secret"], account_id

    def _apply(self, base: str, client_id: Any, secret: Any, account_id: Any) -> None:
        self.base, self.client_id, self.secret, self.account_id = base, client_id, secret, account_id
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
        new = self._resolve(pcfg)
        if new == (self.base, self.client_id, self.secret, self.account_id):
            return False
        self._apply(*new)
        return True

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
