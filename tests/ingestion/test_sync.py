"""Tests for SyncOrchestrator using a fake AccessLink client and in-memory DuckDB."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import duckdb
import httpx
import pytest

from ingestion.polar_accesslink.client import (
    PolarClient,
    PolarRateLimitError,
    _retry_after_seconds,
)
from ingestion.polar_accesslink.sync import SyncOrchestrator
from ingestion.polar_accesslink.windows import date_windows
from storage.duckdb.migrations import run_migrations
from storage.repositories.activity import DuckDBActivityRepository
from storage.repositories.cardio_load import DuckDBCardioLoadRepository
from storage.repositories.metrics import (
    DuckDBRecoveryMetricsRepository,
    DuckDBSleepMetricsRepository,
)
from storage.repositories.sleep import DuckDBSleepRepository

_UID = "sync-test-user"
_TODAY = date.today()


def _ago(days: int) -> date:
    return _TODAY - timedelta(days=days)


def _sleep_payload(day: date, **extra: object) -> dict:
    start = datetime.combine(day - timedelta(days=1), datetime.min.time()).replace(hour=23)
    end = start + timedelta(hours=8)
    return {
        "date": day.isoformat(),
        "sleep_start_time": f"{start.isoformat()}+01:00",
        "sleep_end_time": f"{end.isoformat()}+01:00",
        "deep_sleep": 7200,
        "light_sleep": 14400,
        "rem_sleep": 7200,
        "hypnogram": {"23:00": 3, "01:00": 4, "03:00": 1},
        **extra,
    }


def _recharge_payload(day: date) -> dict:
    return {"date": day.isoformat(), "ans_charge_status": 3, "heart_rate_variability_avg": 45}


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://test")
    return httpx.HTTPStatusError(
        str(code), request=request, response=httpx.Response(code, request=request)
    )


class FakeClient:
    """Serves whatever days were registered; records every request."""

    def __init__(self) -> None:
        self.sleep: dict[date, dict] = {}
        self.recharge: dict[date, dict] = {}
        self.skin: list[dict] = []
        self.cardio: list[dict] = []
        self.failures: dict[str, Exception] = {}
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, path: str, *, params: dict | None = None):
        self.calls.append((path, params))
        if path in self.failures:
            raise self.failures[path]
        recent = _ago(27)
        if path == "/users/sleep":
            return {"nights": [v for d, v in sorted(self.sleep.items()) if d >= recent]}
        if path == "/users/nightly-recharge":
            return {"recharges": [v for d, v in sorted(self.recharge.items()) if d >= recent]}
        for prefix, store in (
            ("/users/sleep/", self.sleep),
            ("/users/nightly-recharge/", self.recharge),
        ):
            if path.startswith(prefix):
                day = date.fromisoformat(path.removeprefix(prefix))
                if day not in store:
                    raise _status_error(404)
                return store[day]
        if path == "/users/biosensing/skintemperature":
            return self._in_range(self.skin, "sleep_date", params) or None
        if path == "/users/cardio-load/date":
            return self._in_range(self.cardio, "date", params)
        return []

    @staticmethod
    def _in_range(records: list[dict], key: str, params: dict) -> list[dict]:
        return [r for r in records if params["from"] <= r[key] <= params["to"]]

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]


@pytest.fixture()
def conn():
    connection = duckdb.connect(":memory:")
    run_migrations(connection)
    yield connection
    connection.close()


def _orchestrator(conn, client: FakeClient) -> SyncOrchestrator:
    return SyncOrchestrator(
        client=client,
        canonical_user_id=_UID,
        activity_repo=DuckDBActivityRepository(conn),
        sleep_repo=DuckDBSleepRepository(conn),
        sleep_metrics_repo=DuckDBSleepMetricsRepository(conn),
        recovery_repo=DuckDBRecoveryMetricsRepository(conn),
        cardio_load_repo=DuckDBCardioLoadRepository(conn),
    )


def _stored_sleep(conn, day: date):
    return DuckDBSleepRepository(conn).get(f"sleep_{_UID}_{day.isoformat()}")


class TestDateWindows:
    def test_28_days_is_one_window(self) -> None:
        start = date(2025, 11, 1)
        assert date_windows(start, date(2025, 11, 28)) == [(start, date(2025, 11, 28))]

    def test_29_days_is_two_windows(self) -> None:
        assert date_windows(date(2025, 11, 1), date(2025, 11, 29)) == [
            (date(2025, 11, 1), date(2025, 11, 28)),
            (date(2025, 11, 29), date(2025, 11, 29)),
        ]

    def test_start_after_end_is_empty(self) -> None:
        assert date_windows(date(2025, 11, 2), date(2025, 11, 1)) == []


class TestStartDate:
    def test_empty_database_uses_28_days(self, conn) -> None:
        assert _orchestrator(conn, FakeClient()).sync_all().start_date == _ago(28)

    def test_catches_up_from_the_oldest_latest_type(self, conn) -> None:
        cardio = DuckDBCardioLoadRepository(conn)
        cardio.upsert(_UID, _ago(60), 10.0, 1.0, 1.0)
        client = FakeClient()
        client.recharge[_ago(2)] = _recharge_payload(_ago(2))
        _orchestrator(conn, client).sync_all()
        # recharge is recent, cardio load is 60 days old: cardio wins
        assert _orchestrator(conn, client).sync_all().start_date == _ago(60)

    def test_recent_data_still_covers_28_days(self, conn) -> None:
        DuckDBCardioLoadRepository(conn).upsert(_UID, _ago(1), 10.0, 1.0, 1.0)
        assert _orchestrator(conn, FakeClient()).sync_all().start_date == _ago(28)

    def test_catch_up_is_capped_at_365_days(self, conn) -> None:
        DuckDBCardioLoadRepository(conn).upsert(_UID, _ago(900), 10.0, 1.0, 1.0)
        assert _orchestrator(conn, FakeClient()).sync_all().start_date == _ago(365)

    def test_since_wins(self, conn) -> None:
        result = _orchestrator(conn, FakeClient()).sync_all(since=_ago(500))
        assert result.start_date == _ago(500)

    def test_future_since_rejected_before_any_request(self, conn) -> None:
        client = FakeClient()
        with pytest.raises(ValueError, match="future"):
            _orchestrator(conn, client).sync_all(since=_TODAY + timedelta(days=1))
        assert client.calls == []


class TestOlderDays:
    def test_fetched_oldest_first_and_404_is_not_an_error(self, conn) -> None:
        client = FakeClient()
        for day in (_ago(40), _ago(38), _ago(2)):
            client.sleep[day] = _sleep_payload(day)
            client.recharge[day] = _recharge_payload(day)

        result = _orchestrator(conn, client).sync_all(since=_ago(40))

        assert result.errors == []
        assert result.sleep_nights_synced == 3
        assert result.recharge_nights_synced == 3
        older = [p for p in client.paths() if p.startswith("/users/sleep/")]
        assert older == [f"/users/sleep/{_ago(n)}" for n in range(40, 27, -1)]
        assert _stored_sleep(conn, _ago(40)).stage_intervals

    def test_stored_days_are_skipped(self, conn) -> None:
        client = FakeClient()
        client.sleep[_ago(40)] = _sleep_payload(_ago(40))
        client.recharge[_ago(40)] = _recharge_payload(_ago(40))
        _orchestrator(conn, client).sync_all(since=_ago(40))
        client.calls.clear()

        _orchestrator(conn, client).sync_all(since=_ago(40))

        assert f"/users/sleep/{_ago(40)}" not in client.paths()
        assert f"/users/nightly-recharge/{_ago(40)}" not in client.paths()

    def test_stored_night_without_timeline_is_repaired(self, conn) -> None:
        day = _ago(40)
        client = FakeClient()
        client.sleep[day] = _sleep_payload(day, hypnogram=None)
        client.recharge[day] = _recharge_payload(day)
        _orchestrator(conn, client).sync_all(since=day)
        assert _stored_sleep(conn, day).stage_intervals == []

        client.sleep[day] = _sleep_payload(day)
        client.calls.clear()
        _orchestrator(conn, client).sync_all(since=day)

        assert _stored_sleep(conn, day).stage_intervals
        assert f"/users/nightly-recharge/{day}" not in client.paths()

    def test_one_failing_day_does_not_stop_others(self, conn) -> None:
        client = FakeClient()
        for day in (_ago(40), _ago(39)):
            client.sleep[day] = _sleep_payload(day)
        client.failures[f"/users/sleep/{_ago(40)}"] = _status_error(500)

        result = _orchestrator(conn, client).sync_all(since=_ago(40))

        assert result.errors == [f"sleep sync failed for {_ago(40)}"]
        assert _stored_sleep(conn, _ago(39)) is not None

    def test_rate_limit_stops_everything_and_a_rerun_resumes(self, conn) -> None:
        client = FakeClient()
        for day in (_ago(40), _ago(39), _ago(2)):
            client.sleep[day] = _sleep_payload(day)
        client.failures[f"/users/sleep/{_ago(39)}"] = PolarRateLimitError(120)

        result = _orchestrator(conn, client).sync_all(since=_ago(40))

        assert result.errors == ["rate limit reached, run again in 2 min"]
        assert client.paths()[-1] == f"/users/sleep/{_ago(39)}"
        assert _stored_sleep(conn, _ago(40)) is not None
        # the recent list must not be written past the hole
        assert _stored_sleep(conn, _ago(2)) is None

        client.failures.clear()
        result = _orchestrator(conn, client).sync_all(since=_ago(40))
        assert result.errors == []
        assert _stored_sleep(conn, _ago(39)) is not None
        assert _stored_sleep(conn, _ago(2)) is not None

    def test_rate_limit_on_a_list_fetch_is_not_swallowed(self, conn) -> None:
        client = FakeClient()
        client.failures["/users/sleep"] = PolarRateLimitError(None)

        result = _orchestrator(conn, client).sync_all()

        assert result.errors == ["rate limit reached, run again later"]
        assert "/users/nightly-recharge" not in client.paths()


class TestWindowedData:
    def test_cardio_and_skin_temperature_use_28_day_windows(self, conn) -> None:
        client = FakeClient()
        _orchestrator(conn, client).sync_all(since=_ago(56))
        for path in ("/users/cardio-load/date", "/users/biosensing/skintemperature"):
            spans = [
                (date.fromisoformat(p["to"]) - date.fromisoformat(p["from"])).days + 1
                for called, p in client.calls
                if called == path
            ]
            assert spans == [28, 28, 1]

    def test_skin_temperature_updates_recovery_rows_only(self, conn) -> None:
        client = FakeClient()
        client.recharge[_ago(2)] = _recharge_payload(_ago(2))
        client.skin = [
            {
                "sleep_date": _ago(n).isoformat(),
                "sleep_time_skin_temperature_celsius": 34.5,
                "deviation_from_baseline_celsius": -1000.0,
            }
            for n in (3, 2)
        ]

        result = _orchestrator(conn, client).sync_all()

        assert result.errors == []
        assert result.skin_temperature_nights_synced == 1
        row = DuckDBRecoveryMetricsRepository(conn).get(_UID, _ago(2))
        assert row.mean_skin_temperature_celsius == pytest.approx(34.5)
        assert row.contributors.temperature_deviation_celsius is None
        assert DuckDBRecoveryMetricsRepository(conn).get(_UID, _ago(3)) is None


class TestRateLimitClient:
    def test_uses_reset_of_the_exhausted_limit(self) -> None:
        headers = httpx.Headers(
            {
                "ratelimit-limit": "520, 5100",
                "ratelimit-reset": "59, 85559",
                "ratelimit-usage": "43, 5100",
            }
        )
        assert _retry_after_seconds(headers) == 85559

    @pytest.mark.parametrize(
        ("headers", "expected"),
        [({}, None), ({"ratelimit-reset": "soon"}, None), ({"ratelimit-reset": "59, 85559"}, 59)],
    )
    def test_tolerates_missing_or_malformed_headers(self, headers, expected) -> None:
        assert _retry_after_seconds(httpx.Headers(headers)) == expected

    def test_429_raises_without_retry(self, monkeypatch) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(429, headers={"ratelimit-reset": "30, 100"})

        real_client = httpx.Client
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(handler)),
        )
        client = PolarClient.__new__(PolarClient)
        client._token = type("T", (), {"access_token": "x"})()

        with pytest.raises(PolarRateLimitError) as err:
            client.get("/users/sleep")
        assert err.value.retry_after_seconds == 30
        assert len(requests) == 1
