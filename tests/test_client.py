from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from polestar import client as client_mod
from polestar.client import VEHICLES_TTL, PolestarClient, parse_retry_after

Script = Callable[[httpx.Request], httpx.Response]
Make = Callable[[Script], tuple[PolestarClient, list[httpx.Request], list[float]]]


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Make:
    """A client over a scripted fake transport: `script(request)` returns the response. No network, no .env."""
    monkeypatch.setattr(client_mod, "load_dotenv", lambda: None)
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    for var in ("POLESTAR_APP_ID", "POLESTAR_SECRET", "POLESTAR_ACCOUNT_ID", "POLESTAR_M2M_ENDPOINT", "POLESTAR_VIN"):
        monkeypatch.delenv(var, raising=False)
    sleeps = []
    monkeypatch.setattr(client_mod.time, "sleep", sleeps.append)

    def build(script: Script) -> tuple[PolestarClient, list[httpx.Request], list[float]]:
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path.endswith("/token"):
                return httpx.Response(
                    200,
                    json={"accessToken": f"tok{sum(c.url.path.endswith('/token') for c in calls)}", "expiresIn": 3600},
                )
            return script(request)

        http = httpx.Client(transport=httpx.MockTransport(handler))
        return PolestarClient("https://api.test/token", "app", "secret", http), calls, sleeps

    return build


def gets(calls: list[httpx.Request]) -> list[httpx.Request]:
    return [c for c in calls if not c.url.path.endswith("/token")]


def test_base_url_strips_token_suffix_and_account_id_defaults_to_app_id(make: Make) -> None:
    c, _, _ = make(lambda r: httpx.Response(200, json={}))
    assert c.base == "https://api.test" and c.account_id == "app"


def test_token_is_cached_across_calls(make: Make) -> None:
    c, calls, _ = make(lambda r: httpx.Response(200, json={"data": {}}))
    c.telemetry("V", "battery")
    c.telemetry("V", "battery")
    assert len(gets(calls)) == 2
    assert len(calls) - len(gets(calls)) == 1


def test_request_carries_bearer_and_client_id(make: Make) -> None:
    c, calls, _ = make(lambda r: httpx.Response(200, json={}))
    c.vehicles()
    req = gets(calls)[0]
    assert req.headers["authorization"] == "Bearer tok1" and req.headers["x-client-id"] == "app"


def test_domain_paths_use_kebab_case_and_charging_prefix(make: Make) -> None:
    c, calls, _ = make(lambda r: httpx.Response(200, json={}))
    c.telemetry("V", "parkingClimatization")
    c.telemetry("V", "targetSoc")
    c.telemetry("V", "battery")
    assert [r.url.path for r in gets(calls)] == [
        "/v1/vehicles/V/telemetry/parking-climatization",
        "/v1/vehicles/V/charging/target-soc",
        "/v1/vehicles/V/telemetry/battery",
    ]


def test_503_is_retried_with_backoff(make: Make) -> None:
    answers = iter([503, 502, 200])
    c, _calls, sleeps = make(lambda r: httpx.Response(next(answers), json={"ok": True}))
    assert c.vehicles() == {"ok": True}
    assert sleeps == [1, 2]


def test_429_raises_immediately_without_retry(make: Make) -> None:
    c, calls, sleeps = make(lambda r: httpx.Response(429, headers={"Retry-After": "120"}, json={}))
    with pytest.raises(httpx.HTTPStatusError) as exc:
        c.telemetry("V", "battery")
    assert len(gets(calls)) == 1 and sleeps == []
    assert exc.value.response.headers["Retry-After"] == "120"


def test_503_honours_retry_after_capped_at_a_minute(make: Make) -> None:
    answers = iter([(503, {"Retry-After": "3"}), (503, {"Retry-After": "999"}), (200, {})])
    c, _, sleeps = make(lambda r: httpx.Response((a := next(answers))[0], headers=a[1], json={}))
    c.vehicles()
    assert sleeps == [3, 60]


def test_get_without_attempts_raises(make: Make) -> None:
    c, calls, _ = make(lambda r: httpx.Response(200, json={}))
    with pytest.raises(RuntimeError, match="retries must be at least 1"):
        c._get("/v1/vehicles", retries=0)
    assert calls == []


def test_parse_retry_after() -> None:
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after(" 0 ") == 0.0
    assert parse_retry_after("120") == 120.0
    now = 1_700_000_000.0
    future = format_datetime(datetime.fromtimestamp(now + 45, tz=UTC), usegmt=True)
    past = format_datetime(datetime.fromtimestamp(now - 30, tz=UTC), usegmt=True)
    assert parse_retry_after(future, now=now) == pytest.approx(45.0, abs=1.0)
    assert parse_retry_after(past, now=now) == 0.0
    for bad in (None, "", "   ", "-5", "nan", "inf", "not-a-date"):
        assert parse_retry_after(bad, now=now) is None


def test_vehicles_is_cached_until_ttl_expires(make: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(client_mod.time, "time", lambda: now[0])
    c, calls, _ = make(lambda r: httpx.Response(200, json={"data": ["VIN1"]}))
    assert c.vehicles() == {"data": ["VIN1"]}
    now[0] += VEHICLES_TTL - 1
    assert c.vehicles() == {"data": ["VIN1"]}
    assert len(gets(calls)) == 1
    now[0] += 1
    assert c.vehicles() == {"data": ["VIN1"]}
    assert len(gets(calls)) == 2


def test_vehicles_does_not_cache_empty_list(make: Make) -> None:
    answers = iter([{"data": []}, {"data": ["VIN1"]}])
    c, calls, _ = make(lambda r: httpx.Response(200, json=next(answers)))
    assert c.vehicles() == {"data": []}
    assert c.vehicles() == {"data": ["VIN1"]}
    assert len(gets(calls)) == 2


def test_polestar_vin_skips_vehicles_endpoint(make: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text('[polestar]\nvin = "TOMLVIN"\n')
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    c, calls, _ = make(lambda r: httpx.Response(500, json={}))
    # Re-apply config path because `make` sets it to missing.toml.
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    assert c.vehicles() == {"data": ["TOMLVIN"]}
    assert calls == []

    monkeypatch.setenv("POLESTAR_VIN", " VIN1 ")
    assert c.vehicles() == {"data": ["VIN1"]}
    assert calls == []

    monkeypatch.setenv("POLESTAR_VIN", "   ")
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    c, calls, _ = make(lambda r: httpx.Response(200, json={"data": ["VIN3"]}))
    assert c.vehicles() == {"data": ["VIN3"]}
    assert [r.url.path for r in gets(calls)] == ["/v1/vehicles"]


def test_401_fetches_a_new_token_and_retries(make: Make) -> None:
    c, calls, _ = make(
        lambda r: httpx.Response(401 if r.headers["authorization"] == "Bearer tok1" else 200, json={"ok": 1})
    )
    assert c.vehicles() == {"ok": 1}
    assert [r.headers["authorization"] for r in gets(calls)] == ["Bearer tok1", "Bearer tok2"]


def test_404_raises_without_retry(make: Make) -> None:
    c, calls, sleeps = make(lambda r: httpx.Response(404, json={}))
    with pytest.raises(httpx.HTTPStatusError):
        c.telemetry("V", "chargeLocations")
    assert len(gets(calls)) == 1 and sleeps == []


def test_gives_up_after_three_server_errors(make: Make) -> None:
    c, calls, _ = make(lambda r: httpx.Response(503, json={}))
    with pytest.raises(httpx.HTTPStatusError):
        c.vehicles()
    assert len(gets(calls)) == 3


def test_defaults_endpoint_and_empty_account_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "load_dotenv", lambda: None)
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("POLESTAR_M2M_ENDPOINT", raising=False)
    monkeypatch.setenv("POLESTAR_APP_ID", "my-app")
    monkeypatch.setenv("POLESTAR_SECRET", "my-secret")
    monkeypatch.setenv("POLESTAR_ACCOUNT_ID", "")
    c = PolestarClient(http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))
    assert c.base == "https://pc-api.polestar.com/eu-north-1/data-portal/m2m"
    assert c.account_id == "my-app"


def test_credentials_from_toml_and_env_override_and_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "load_dotenv", lambda: None)
    for var in ("POLESTAR_APP_ID", "POLESTAR_SECRET", "POLESTAR_ACCOUNT_ID", "POLESTAR_M2M_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "missing.toml"))
    with pytest.raises(ValueError, match="POLESTAR_APP_ID"):
        PolestarClient(http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))

    cfg = tmp_path / "c.toml"
    cfg.write_text("""
[polestar]
app_id = "toml-app"
secret = "toml-secret"
account_id = "toml-acct"
m2m_endpoint = "https://toml.example/m2m/token"
""")
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    c = PolestarClient(http=http)
    assert (c.base, c.client_id, c.secret, c.account_id) == (
        "https://toml.example/m2m",
        "toml-app",
        "toml-secret",
        "toml-acct",
    )

    monkeypatch.setenv("POLESTAR_APP_ID", "env-app")
    monkeypatch.setenv("POLESTAR_ACCOUNT_ID", "env-acct")
    monkeypatch.setenv("POLESTAR_M2M_ENDPOINT", "https://env.example/m2m")
    c2 = PolestarClient(http=http)
    assert (c2.base, c2.client_id, c2.secret, c2.account_id) == (
        "https://env.example/m2m",
        "env-app",
        "toml-secret",
        "env-acct",
    )
