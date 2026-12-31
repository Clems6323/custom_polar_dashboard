"""SyncOrchestrator — coordinates all Polar AccessLink ingestion pipelines.

Sync order (matches data dependency):
  1. Exercises  → ActivitySession objects stored via ActivityRepository
  2. Sleep      → SleepSession + SleepMetrics stored via their repositories
  3. Nightly recharge → RecoveryMetrics stored via RecoveryMetricsRepository
  4. Skin temperature → updates the recovery rows written in step 3
  5. Activity summaries → daily steps/calories counts
  6. Cardio load → daily records stored via the cardio load repository

The list endpoints only cover the last 28 days, so older days are fetched one
at a time (sleep, recharge) or in 28-day windows (skin temperature, cardio load).

All endpoints use the token-based user identification pattern (no user ID in
path).  All repositories are injected so the orchestrator is testable without
a real Polar API connection.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from ingestion.normalization.activity import normalize_activity_summary
from ingestion.normalization.exercise import normalize_exercise
from ingestion.normalization.nightly_recharge import normalize_nightly_recharge
from ingestion.normalization.skin_temperature import normalize_skin_temperature
from ingestion.normalization.sleep import normalize_sleep
from ingestion.polar_accesslink.client import PolarClient, PolarRateLimitError
from ingestion.polar_accesslink.endpoints import (
    ActivityEndpoint,
    CardioLoadEndpoint,
    ExerciseEndpoint,
    NightlyRechargeEndpoint,
    SkinTemperatureEndpoint,
    SleepEndpoint,
)
from ingestion.polar_accesslink.models import PolarSleepData
from ingestion.polar_accesslink.windows import date_windows
from storage.repositories.cardio_load import DuckDBCardioLoadRepository
from storage.repositories.protocols import (
    ActivityRepository,
    RecoveryMetricsRepository,
    SleepMetricsRepository,
    SleepRepository,
)

logger = logging.getLogger(__name__)

# Days covered by the list endpoints, and the furthest automatic catch-up goes
_LIST_DAYS = 28
_MAX_CATCH_UP_DAYS = 365


class SyncResult:
    """Summary of a completed sync run."""

    __slots__ = (
        "activity_days_synced",
        "cardio_load_days_synced",
        "errors",
        "exercises_synced",
        "recharge_nights_synced",
        "skin_temperature_nights_synced",
        "sleep_nights_synced",
        "start_date",
    )

    def __init__(self) -> None:
        self.exercises_synced = 0
        self.sleep_nights_synced = 0
        self.recharge_nights_synced = 0
        self.activity_days_synced = 0
        self.cardio_load_days_synced = 0
        self.skin_temperature_nights_synced = 0
        self.start_date: date = date.today() - timedelta(days=_LIST_DAYS)
        self.errors: list[str] = []

    def __repr__(self) -> str:
        return (
            f"SyncResult("
            f"exercises={self.exercises_synced}, "
            f"sleep={self.sleep_nights_synced}, "
            f"recharge={self.recharge_nights_synced}, "
            f"activity={self.activity_days_synced}, "
            f"cardio_load={self.cardio_load_days_synced}, "
            f"skin_temperature={self.skin_temperature_nights_synced}, "
            f"start={self.start_date}, "
            f"errors={len(self.errors)})"
        )


class SyncOrchestrator:
    """Orchestrates all Polar AccessLink ingestion pipelines for one user.

    Each sync method is independent; failures in one pipeline do not abort
    others.  All errors are accumulated in ``SyncResult.errors``.
    """

    def __init__(
        self,
        client: PolarClient,
        canonical_user_id: str,
        activity_repo: ActivityRepository,
        sleep_repo: SleepRepository,
        sleep_metrics_repo: SleepMetricsRepository,
        recovery_repo: RecoveryMetricsRepository,
        cardio_load_repo: DuckDBCardioLoadRepository | None = None,
    ) -> None:
        self._client = client
        self._user_id = canonical_user_id
        self._activity_repo = activity_repo
        self._sleep_repo = sleep_repo
        self._sleep_metrics_repo = sleep_metrics_repo
        self._recovery_repo = recovery_repo
        self._cardio_load_repo = cardio_load_repo

    def sync_all(self, since: date | None = None) -> SyncResult:
        """Run all sync pipelines and return a consolidated result.

        Args:
            since: Oldest date to fetch. Defaults to catching up from the last
                stored day (at most 365 days back, at least 28).

        Raises:
            ValueError: ``since`` is in the future.
        """
        today = date.today()
        if since is not None and since > today:
            raise ValueError(f"Start date {since} is in the future")
        result = SyncResult()
        result.start_date = since or self._catch_up_start(today)
        try:
            self._sync_exercises(result)
            self._sync_sleep(result)
            self._sync_nightly_recharge(result)
            self._sync_skin_temperature(result)
            self._sync_activity_summaries(result)
            self._sync_cardio_load(result)
        except PolarRateLimitError as exc:
            # Whatever was stored is kept; a later run picks up the rest
            result.errors.append(str(exc))
            logger.warning("Sync stopped: %s", exc)
        logger.info("Sync complete: %s", result)
        return result

    # ------------------------------------------------------------------
    # Date range
    # ------------------------------------------------------------------

    def _catch_up_start(self, today: date) -> date:
        """Oldest date to fetch when none was requested."""
        epoch = date(2000, 1, 1)
        latest: list[date] = []

        sessions = self._sleep_repo.list_latest(self._user_id, 1)
        if sessions:
            latest.append(sessions[0].end_time.date())
        recovery = self._recovery_repo.list_by_date_range(self._user_id, epoch, today)
        if recovery:
            latest.append(recovery[-1].record_date)
        if self._cardio_load_repo is not None:
            cardio = self._cardio_load_repo.list_by_date_range(self._user_id, epoch, today)
            if cardio:
                latest.append(cardio[-1]["date"])

        default = today - timedelta(days=_LIST_DAYS)
        if not latest:
            return default
        return max(min(default, *latest), today - timedelta(days=_MAX_CATCH_UP_DAYS))

    def _older_days(self, start: date) -> list[date]:
        """Days from ``start`` that the list endpoints no longer cover, oldest first."""
        newest = date.today() - timedelta(days=_LIST_DAYS)
        return [start + timedelta(days=i) for i in range((newest - start).days + 1)]

    # ------------------------------------------------------------------
    # Exercise sync (list-based)
    # ------------------------------------------------------------------

    def _sync_exercises(self, result: SyncResult) -> None:
        endpoint = ExerciseEndpoint(self._client)
        try:
            exercise_records = endpoint.list_exercise_data()
        except PolarRateLimitError:
            raise
        except Exception:
            result.errors.append("exercise list fetch failed")
            logger.error("Exercise list fetch failed", exc_info=True)
            return

        sessions = []
        for polar_ex in exercise_records:
            try:
                session = normalize_exercise(polar_ex, self._user_id)
                sessions.append(session)
            except Exception:
                result.errors.append(f"normalization failed for exercise {polar_ex.id}")
                logger.error("Exercise normalization failed", exc_info=True)

        if sessions:
            self._activity_repo.upsert_batch(sessions)
            result.exercises_synced += len(sessions)

    # ------------------------------------------------------------------
    # Sleep sync (per-day for older dates, then list-based)
    # ------------------------------------------------------------------

    def _sync_sleep(self, result: SyncResult) -> None:
        endpoint = SleepEndpoint(self._client)
        # Older days first, so an interrupted run leaves no hole behind the newest day
        for day in self._older_days(result.start_date):
            stored = self._sleep_repo.get(f"sleep_{self._user_id}_{day.isoformat()}")
            if stored is not None and stored.stage_intervals:
                continue
            try:
                polar_sleep = endpoint.get(day.isoformat())
                if polar_sleep is None:
                    continue
                self._store_sleep(polar_sleep)
                result.sleep_nights_synced += 1
            except PolarRateLimitError:
                raise
            except Exception:
                result.errors.append(f"sleep sync failed for {day}")
                logger.error("Sleep sync failed for %s", day, exc_info=True)

        try:
            sleep_records = endpoint.list_sleep_data()
        except PolarRateLimitError:
            raise
        except Exception:
            result.errors.append("sleep list fetch failed")
            logger.error("Sleep list fetch failed", exc_info=True)
            return

        for polar_sleep in sleep_records:
            try:
                self._store_sleep(polar_sleep)
                result.sleep_nights_synced += 1
            except Exception:
                result.errors.append(f"sleep normalization failed for {polar_sleep.date}")
                logger.error(
                    "Sleep normalization failed for %s", polar_sleep.date, exc_info=True
                )

    def _store_sleep(self, polar_sleep: PolarSleepData) -> None:
        session, metrics = normalize_sleep(polar_sleep, self._user_id)
        self._sleep_repo.upsert(session)
        self._sleep_metrics_repo.upsert(metrics)

    # ------------------------------------------------------------------
    # Nightly recharge sync (per-day for older dates, then list-based)
    # ------------------------------------------------------------------

    def _sync_nightly_recharge(self, result: SyncResult) -> None:
        endpoint = NightlyRechargeEndpoint(self._client)
        for day in self._older_days(result.start_date):
            if self._recovery_repo.get(self._user_id, day) is not None:
                continue
            try:
                polar_nr = endpoint.get(day.isoformat())
                if polar_nr is None:
                    continue
                self._recovery_repo.upsert(normalize_nightly_recharge(polar_nr, self._user_id))
                result.recharge_nights_synced += 1
            except PolarRateLimitError:
                raise
            except Exception:
                result.errors.append(f"recharge sync failed for {day}")
                logger.error("Recharge sync failed for %s", day, exc_info=True)

        try:
            recharge_records = endpoint.list_recharge_data()
        except PolarRateLimitError:
            raise
        except Exception:
            result.errors.append("nightly recharge list fetch failed")
            logger.error("Nightly recharge list fetch failed", exc_info=True)
            return

        for polar_nr in recharge_records:
            try:
                recovery = normalize_nightly_recharge(polar_nr, self._user_id)
                self._recovery_repo.upsert(recovery)
                result.recharge_nights_synced += 1
            except Exception:
                result.errors.append(f"recharge normalization failed for {polar_nr.date}")
                logger.error(
                    "Recharge normalization failed for %s", polar_nr.date, exc_info=True
                )

    # ------------------------------------------------------------------
    # Skin temperature sync (28-day windows; updates recovery rows)
    # ------------------------------------------------------------------

    def _sync_skin_temperature(self, result: SyncResult) -> None:
        endpoint = SkinTemperatureEndpoint(self._client)
        for start, end in date_windows(result.start_date, date.today()):
            try:
                records = endpoint.list_range(start, end)
            except PolarRateLimitError:
                raise
            except Exception:
                result.errors.append(f"skin temperature fetch failed for {start} to {end}")
                logger.error("Skin temperature fetch failed", exc_info=True)
                continue

            for rec in records:
                try:
                    night = normalize_skin_temperature(rec)
                    if night.temperature_celsius is None and night.deviation_celsius is None:
                        continue
                    if self._recovery_repo.set_skin_temperature(
                        self._user_id,
                        night.record_date,
                        night.temperature_celsius,
                        night.deviation_celsius,
                    ):
                        result.skin_temperature_nights_synced += 1
                    else:
                        logger.info(
                            "Skin temperature for %s skipped: no recovery row", night.record_date
                        )
                except Exception:
                    result.errors.append(f"skin temperature sync failed for {rec.sleep_date}")
                    logger.error(
                        "Skin temperature sync failed for %s", rec.sleep_date, exc_info=True
                    )

    # ------------------------------------------------------------------
    # Activity summary sync (list-based)
    # ------------------------------------------------------------------

    def _sync_activity_summaries(self, result: SyncResult) -> None:
        endpoint = ActivityEndpoint(self._client)
        try:
            activity_records = endpoint.list_activity_data()
        except PolarRateLimitError:
            raise
        except Exception:
            result.errors.append("activity list fetch failed")
            logger.error("Activity list fetch failed", exc_info=True)
            return

        for polar_act in activity_records:
            try:
                normalize_activity_summary(polar_act)
                result.activity_days_synced += 1
            except Exception:
                result.errors.append(f"normalization failed for activity {polar_act.id}")
                logger.error("Activity normalization failed", exc_info=True)

    # ------------------------------------------------------------------
    # Cardio load sync (28-day windows, daily records)
    # ------------------------------------------------------------------

    def _sync_cardio_load(self, result: SyncResult) -> None:
        if self._cardio_load_repo is None:
            return
        endpoint = CardioLoadEndpoint(self._client)
        for start, end in date_windows(result.start_date, date.today()):
            try:
                records = endpoint.list_range(start, end)
            except PolarRateLimitError:
                raise
            except Exception:
                result.errors.append(f"cardio load fetch failed for {start} to {end}")
                logger.error("Cardio load fetch failed", exc_info=True)
                continue

            for rec in records:
                try:
                    record_date = date.fromisoformat(rec.date)
                    self._cardio_load_repo.upsert(
                        user_id=self._user_id,
                        record_date=record_date,
                        cardio_load=rec.cardio_load,
                        strain=rec.strain,
                        tolerance=rec.tolerance,
                    )
                    result.cardio_load_days_synced += 1
                except Exception:
                    result.errors.append(f"cardio load upsert failed for {rec.date}")
                    logger.error("Cardio load upsert failed for %s", rec.date, exc_info=True)
