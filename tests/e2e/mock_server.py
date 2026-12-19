"""Minimal stdlib HTTP mock for Docker Compose E2E tests (Polestar M2M, alerts, OpenAI LLM)."""

import json
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIN = "E2EVIN00000000001"
TOKEN = "e2e-token"
T0 = 1767348000  # 2026-01-02T10:00:00Z (ISO week 2026-W01)
T1 = T0 + 900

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
    def log_message(self, *_args):
        return

    def _send(self, status, body, ctype="application/json"):
        raw = (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, method, path, body=""):
        with LOCK:
            REQUESTS.append({"method": method, "path": path, "body": body})

    def _authed(self):
        return self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def do_GET(self):  # noqa: N802
        global STEP
        path = self.path.split("?", 1)[0]
        if path == "/_mock/health":
            return self._send(200, {"ok": True})
        if path == "/_mock/requests":
            with LOCK:
                return self._send(200, list(REQUESTS))

        self._record("GET", path)
        if path in ("/heartbeat", "/heartbeat/fail"):
            return self._send(200, "ok", "text/plain")
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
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

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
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


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()
