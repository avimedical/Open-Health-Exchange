"""
Two workers refreshing the same user's Withings token at once.
"""

import threading
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from social_django.models import UserSocialAuth

from ingestors.api_clients import TokenExpiredError, UnifiedHealthDataClient
from ingestors.circuit_breaker import get_withings_circuit_breaker
from ingestors.health_data_constants import DateRange, HealthDataType, Provider
from ingestors.health_data_service import HealthDataSyncService


class FakeWithings:
    """Rotates the refresh token and rejects the same one twice, as Withings does"""

    def __init__(self):
        self.refreshed_with = []
        self.lock = threading.Lock()
        self.both_hold_the_old_token = threading.Barrier(2)

    def post(self, url, data=None, headers=None, **kwargs):
        response = MagicMock()
        if url.endswith("/v2/oauth2"):
            with self.lock:
                repeated = data["refresh_token"] in self.refreshed_with
                self.refreshed_with.append(data["refresh_token"])
            if repeated:
                response.json.return_value = {"status": 601, "error": "Same arguments in less than 10 seconds"}
                return response
            time.sleep(0.3)
            response.json.return_value = {"status": 0, "body": {"access_token": "a2", "refresh_token": "r2"}}
        elif headers["Authorization"] == "Bearer a1":
            self.both_hold_the_old_token.wait(timeout=5)
            response.json.return_value = {"status": 401, "error": "invalid_token"}
        else:
            measure = {"grpid": 1, "date": 1700000000, "measures": [{"type": 11, "value": 70, "unit": 0}]}
            response.json.return_value = {"status": 0, "body": {"measuregrps": [measure]}}
        return response


def set_lock_timeout(value):
    with connection.cursor() as cursor:
        cursor.execute(f"SET lock_timeout = {value}")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("session_lock_timeout", ["0", "100"])
def test_parallel_syncs_refresh_the_token_once(session_lock_timeout):
    user = get_user_model().objects.create(username="user-1")
    UserSocialAuth.objects.create(
        user=user, provider="withings", uid="1", extra_data={"access_token": "a1", "refresh_token": "r1"}
    )
    get_withings_circuit_breaker().force_close()
    withings = FakeWithings()
    date_range = DateRange(datetime(2023, 11, 14, tzinfo=UTC), datetime(2023, 11, 15, tzinfo=UTC))
    fetched = []

    def sync():
        client = UnifiedHealthDataClient()
        client.session.post = withings.post
        try:
            set_lock_timeout(session_lock_timeout)
            fetched.append(client.get_health_data(Provider.WITHINGS, HealthDataType.HEART_RATE, "user-1", date_range))
        finally:
            set_lock_timeout("DEFAULT")
            connection.close()

    workers = [threading.Thread(target=sync) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=20)

    assert [len(records) for records in fetched] == [1, 1]
    assert withings.refreshed_with == ["r1"]
    assert UserSocialAuth.objects.get(user=user).extra_data["refresh_token"] == "r2"


@pytest.mark.django_db(transaction=True)
def test_sync_fails_when_the_token_lock_cannot_be_had(settings):
    settings.FHIR_BASE_URL = "https://fhir.invalid/fhir"
    settings.FHIR_AUTH_TOKEN_VALUE = "token"
    user = get_user_model().objects.create(username="user-1")
    social_auth = UserSocialAuth.objects.create(
        user=user, provider="withings", uid="1", extra_data={"access_token": "a1", "refresh_token": "r1"}
    )
    get_withings_circuit_breaker().force_close()
    client = UnifiedHealthDataClient()
    rejected = MagicMock()
    rejected.json.return_value = {"status": 401, "error": "invalid_token"}
    client.session.post = MagicMock(return_value=rejected)
    locked, release = threading.Event(), threading.Event()

    def hold_the_lock():
        try:
            with transaction.atomic():
                UserSocialAuth.objects.select_for_update().get(pk=social_auth.pk)
                locked.set()
                release.wait(timeout=10)
        finally:
            connection.close()

    holder = threading.Thread(target=hold_the_lock)
    holder.start()
    try:
        assert locked.wait(timeout=5)
        set_lock_timeout("100")
        with (
            patch("ingestors.api_clients._unified_client", client),
            patch("ingestors.api_clients.REFRESH_TIMEOUT", (0.05, 0.05)),
        ):
            result = HealthDataSyncService().sync_user_health_data("user-1", "withings", [HealthDataType.HEART_RATE])
    finally:
        set_lock_timeout("DEFAULT")
        release.set()
        holder.join(timeout=10)

    assert result.success is False
    assert "lock timeout" in " ".join(result.errors)


def test_refresh_gives_up_before_the_database_drops_the_row_lock():
    waited = []

    def unreachable(address, timeout, *args, **kwargs):
        waited.append(timeout)
        raise TimeoutError

    social_auth = MagicMock(extra_data={"refresh_token": "r1"})

    with patch("urllib3.util.connection.create_connection", unreachable), patch("time.sleep", waited.append):
        with pytest.raises(TokenExpiredError):
            UnifiedHealthDataClient()._refresh_token(social_auth, Provider.WITHINGS)

    # The holder's transaction has to end soon, and a late answer still has to be read after this
    assert sum(waited) <= 20
