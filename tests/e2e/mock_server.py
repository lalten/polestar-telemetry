"""Minimal stdlib HTTP mock for Docker Compose E2E tests (Polestar M2M, alerts, OpenAI LLM)."""

import json
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from joserfc import jwt
from joserfc.jwk import RSAKey

VIN = "E2EVIN00000000001"
TOKEN = "e2e-token"
T0 = 1767348000  # 2026-01-02T10:00:00Z (ISO week 2026-W01)
T1 = T0 + 900

OIDC_KEY = RSAKey.generate_key(2048, parameters={"kid": "e2e", "use": "sig", "alg": "RS256"})
OIDC_CLIENT_ID = "e2e-client"
OIDC_REDIRECT_URI = "http://localhost:8501/oauth2callback"
OIDC_USER = "admin@example.com"
OIDC_CODES = {}
FAIL_API = False

LOCK = threading.Lock()
REQUESTS = []
STEP = 0

# Two-step trip in 2026-W01 so report generation passes the data gate deterministically.
STEP_DATA = {
    "telemetry/battery": (
        {
            "batteryChargeLevelPercentage": 64,
            "estimatedDistanceToEmptyKm": 285,
            "chargingStatusV2": "CHARGING_STATUS_V2_IDLE",
            "chargerConnectionStatus": "CHARGER_CONNECTION_STATUS_DISCONNECTED",
            "timestamp": {"seconds": T0},
            "metaEventId": "bat-1",
        },
        {
            "batteryChargeLevelPercentage": 60,
            "estimatedDistanceToEmptyKm": 267,
            "chargingStatusV2": "CHARGING_STATUS_V2_IDLE",
            "chargerConnectionStatus": "CHARGER_CONNECTION_STATUS_DISCONNECTED",
            "timestamp": {"seconds": T1},
            "metaEventId": "bat-2",
        },
    ),
    "telemetry/odometer": (
        {"odometerMeters": 18400000, "timestamp": {"seconds": T0}, "metaEventId": "odo-1"},
        {"odometerMeters": 18415000, "timestamp": {"seconds": T1}, "metaEventId": "odo-2"},
    ),
    "telemetry/availability": (
        {
            "usageMode": "USAGE_MODE_DRIVING",
            "availabilityStatus": "AVAILABILITY_STATUS_AVAILABLE",
            "timestamp": {"seconds": T0},
            "metaEventId": "avail-1",
        },
        {
            "usageMode": "USAGE_MODE_INACTIVE",
            "availabilityStatus": "AVAILABILITY_STATUS_AVAILABLE",
            "timestamp": {"seconds": T1},
            "metaEventId": "avail-2",
        },
    ),
    "telemetry/location": (
        {
            "coordinate": {"latitude": 57.6950, "longitude": 11.9400},
            "timestamp": {"seconds": T0},
            "metaEventId": "loc-1",
        },
        {
            "coordinate": {"latitude": 57.7089, "longitude": 11.9746},
            "timestamp": {"seconds": T1},
            "metaEventId": "loc-2",
        },
    ),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, status: int, body: Any, ctype: str = "application/json") -> None:
        raw = (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, method: str, path: str, body: str = "") -> None:
        with LOCK:
            REQUESTS.append({"method": method, "path": path, "body": body})

    def _authed(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def do_GET(self) -> None:
        global STEP
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/_mock/health":
            return self._send(200, {"ok": True})
        if path == "/_mock/requests":
            with LOCK:
                return self._send(200, list(REQUESTS))
        if path == "/.well-known/openid-configuration":
            return self._send(
                200,
                {
                    "issuer": "http://mock:8080",
                    "authorization_endpoint": "http://localhost:8080/oidc/authorize",  # opened by the host browser
                    "token_endpoint": "http://mock:8080/oidc/token",
                    "jwks_uri": "http://mock:8080/oidc/jwks",
                    "response_types_supported": ["code"],
                    "subject_types_supported": ["public"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if path == "/oidc/jwks":
            return self._send(200, {"keys": [OIDC_KEY.as_dict(private=False)]})
        if path == "/oidc/authorize":
            qs = parse_qs(parsed.query)
            if qs.get("redirect_uri", [""])[0] != OIDC_REDIRECT_URI:
                return self._send(400, {"error": "invalid_redirect_uri"})
            state = qs.get("state", [""])[0]
            nonce = qs.get("nonce", [""])[0]
            code = secrets.token_urlsafe(16)
            with LOCK:
                OIDC_CODES[code] = {"email": OIDC_USER, "nonce": nonce}
            params = {"code": code}
            if state:
                params["state"] = state
            self.send_response(302)
            self.send_header("Location", f"{OIDC_REDIRECT_URI}?{urlencode(params)}")
            self.end_headers()
            return None

        self._record("GET", path)
        if path in ("/heartbeat", "/heartbeat/fail"):
            return self._send(200, "ok", "text/plain")
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        with LOCK:
            fail_api = FAIL_API
        if fail_api and path.startswith("/v1/"):
            return self._send(500, {"error": "injected failure"})
        if path == "/v1/vehicles":
            return self._send(200, {"data": [VIN]})

        prefix = f"/v1/vehicles/{VIN}/"
        if path.startswith(prefix):
            domain = path[len(prefix) :]
            if domain == "charging/charge-locations":
                return self._send(404, {"error": "not found"})
            with LOCK:
                step = STEP
                if domain == "telemetry/availability":
                    STEP += 1
            if domain in STEP_DATA:
                return self._send(200, {"data": STEP_DATA[domain][min(step, 1)]})
            return self._send(
                200,
                {"data": {"timestamp": {"seconds": T0}, "metaEventId": f"{domain.rsplit('/', 1)[-1]}-1"}},
            )
        self._send(404, {"error": "unknown endpoint"})
        return None

    def do_POST(self) -> None:
        global FAIL_API, OIDC_USER
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
        if path == "/_mock/fail":
            data = json.loads(body or "{}")
            with LOCK:
                FAIL_API = bool(data.get("fail"))
            return self._send(200, {"fail": FAIL_API})
        if path == "/_mock/oidc-user":
            data = json.loads(body or "{}")
            with LOCK:
                OIDC_USER = data["email"]
            return self._send(200, {"email": OIDC_USER})
        if path == "/oidc/token":
            qs = parse_qs(body)
            code = qs.get("code", [""])[0]
            with LOCK:
                entry = OIDC_CODES.pop(code, None)
            if entry is None:
                return self._send(400, {"error": "invalid_grant"})
            now = int(time.time())
            claims = {
                "iss": "http://mock:8080",
                "sub": entry["email"],
                "aud": OIDC_CLIENT_ID,
                "exp": now + 3600,
                "iat": now,
                "email": entry["email"],
                "email_verified": True,
                "name": entry["email"].split("@")[0],
            }
            if entry["nonce"]:
                claims["nonce"] = entry["nonce"]
            id_token = jwt.encode({"alg": "RS256", "kid": "e2e"}, claims, OIDC_KEY)
            return self._send(
                200,
                {
                    "access_token": "e2e-access",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "id_token": id_token,
                },
            )
        self._record("POST", path, body)

        if path == "/token":
            data = json.loads(body or "{}")
            if not data.get("clientId") or not data.get("clientSecret"):
                return self._send(400, {"error": "missing credentials"})
            return self._send(200, {"accessToken": TOKEN, "expiresIn": 3600})
        if path == "/notify":
            return self._send(200, "ok", "text/plain")
        if path == "/v1/chat/completions":
            return self._send(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "## Solid week on the road\n\n"
                                    "- Covered 15 km in one clean trip.\n\n"
                                    "Worth watching: nothing stands out."
                                )
                            }
                        }
                    ]
                },
            )
        self._send(404, {"error": "unknown endpoint"})
        return None


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()
