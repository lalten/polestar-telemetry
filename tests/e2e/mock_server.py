"""Minimal stdlib HTTP mock server for Docker Compose E2E tests.

Serves:
- Polestar Data Portal M2M endpoints (/token, /v1/vehicles, /v1/vehicles/{vin}/...)
- Heartbeat & notify endpoints (/heartbeat, /heartbeat/fail, /notify)
- OpenAI-compatible chat completions endpoint (/v1/chat/completions)
- Inspection/control endpoints (/_mock/health, /_mock/requests, /_mock/reset)

All telemetry uses synthetic values in ISO week 2026-W01 so report generation
passes the data gate deterministically without racing with scheduled reports.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIN = "E2EVIN00000000001"
ACCESS_TOKEN = "e2e-token"
# 2026-01-02T10:00:00Z (ISO week 2026-W01)
T0 = 1767348000
T1 = T0 + 900

OTHER_DOMAINS = (
    "telemetry/exterior",
    "telemetry/health",
    "telemetry/parking-climatization",
    "telemetry/pre-cleaning",
    "charging/target-soc",
    "charging/amp-limit",
    "charging/global-charge-timer",
    "charging/parking-climate-timer",
    "charging/is-at-charge-location",
)


class MockState:
    def __init__(self):
        self._lock = threading.Lock()
        self.requests = []
        self.step = 0

    def record(self, method, path, headers, body):
        with self._lock:
            self.requests.append(
                {
                    "method": method,
                    "path": path,
                    "headers": {k.lower(): v for k, v in headers.items()},
                    "body": body,
                }
            )

    def get_requests(self):
        with self._lock:
            return list(self.requests)

    def reset(self):
        with self._lock:
            self.requests.clear()
            self.step = 0

    def current_step(self, advance=False):
        with self._lock:
            step = self.step
            if advance:
                self.step += 1
            return step


STATE = MockState()


def _domain_payload(domain_path, step):
    if domain_path == "charging/charge-locations":
        return None
    if domain_path == "telemetry/battery":
        if step == 0:
            return {
                "batteryChargeLevelPercentage": 64,
                "estimatedDistanceToEmptyKm": 285,
                "chargingStatusV2": "CHARGING_STATUS_V2_IDLE",
                "chargerConnectionStatus": "CHARGER_CONNECTION_STATUS_DISCONNECTED",
                "timestamp": {"seconds": T0},
                "metaEventId": "bat-1",
            }
        return {
            "batteryChargeLevelPercentage": 60,
            "estimatedDistanceToEmptyKm": 267,
            "chargingStatusV2": "CHARGING_STATUS_V2_IDLE",
            "chargerConnectionStatus": "CHARGER_CONNECTION_STATUS_DISCONNECTED",
            "timestamp": {"seconds": T1},
            "metaEventId": "bat-2",
        }
    if domain_path == "telemetry/odometer":
        if step == 0:
            return {
                "odometerMeters": 18400000,
                "timestamp": {"seconds": T0},
                "metaEventId": "odo-1",
            }
        return {
            "odometerMeters": 18415000,
            "timestamp": {"seconds": T1},
            "metaEventId": "odo-2",
        }
    if domain_path == "telemetry/availability":
        if step == 0:
            return {
                "usageMode": "USAGE_MODE_DRIVING",
                "availabilityStatus": "AVAILABILITY_STATUS_AVAILABLE",
                "timestamp": {"seconds": T0},
                "metaEventId": "avail-1",
            }
        return {
            "usageMode": "USAGE_MODE_INACTIVE",
            "availabilityStatus": "AVAILABILITY_STATUS_AVAILABLE",
            "timestamp": {"seconds": T1},
            "metaEventId": "avail-2",
        }
    if domain_path == "telemetry/location":
        if step == 0:
            return {
                "coordinate": {"latitude": 57.6950, "longitude": 11.9400},
                "timestamp": {"seconds": T0},
                "metaEventId": "loc-1",
            }
        return {
            "coordinate": {"latitude": 57.7089, "longitude": 11.9746},
            "timestamp": {"seconds": T1},
            "metaEventId": "loc-2",
        }
    if domain_path in OTHER_DOMAINS:
        name = domain_path.rsplit("/", 1)[-1]
        return {"timestamp": {"seconds": T0}, "metaEventId": f"{name}-1"}
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def _send_json(self, status, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, status, text):
        raw = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""

    def _authorized(self):
        return self.headers.get("Authorization") == f"Bearer {ACCESS_TOKEN}"

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/_mock/health":
            self._send_json(200, {"ok": True})
            return
        if path == "/_mock/requests":
            self._send_json(200, STATE.get_requests())
            return

        STATE.record("GET", path, self.headers, "")

        if path in ("/heartbeat", "/heartbeat/fail"):
            self._send_text(200, "ok")
            return
        if path == "/v1/vehicles":
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            self._send_json(200, {"data": [VIN]})
            return
        prefix = f"/v1/vehicles/{VIN}/"
        if path.startswith(prefix):
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            domain_path = path[len(prefix) :]
            # Use current step for all domains in the poll cycle, advancing after
            # telemetry/location (which runs before telemetry/availability) or
            # after telemetry/availability so each cycle gets a consistent step.
            step = STATE.current_step(advance=(domain_path == "telemetry/availability"))
            data = _domain_payload(domain_path, step)
            if data is None:
                self._send_json(404, {"error": "not found"})
                return
            self._send_json(200, {"data": data})
            return

        self._send_json(404, {"error": "unknown endpoint"})

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        body = self._read_body()
        if path == "/_mock/reset":
            STATE.reset()
            self._send_json(200, {"ok": True})
            return

        STATE.record("POST", path, self.headers, body)

        if path == "/token":
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid json"})
                return
            if not data.get("clientId") or not data.get("clientSecret"):
                self._send_json(400, {"error": "missing credentials"})
                return
            self._send_json(200, {"accessToken": ACCESS_TOKEN, "expiresIn": 3600})
            return
        if path == "/notify":
            self._send_text(200, "ok")
            return
        if path == "/v1/chat/completions":
            self._send_json(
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
            return

        self._send_json(404, {"error": "unknown endpoint"})


def main():
    port = int(os.environ.get("MOCK_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
