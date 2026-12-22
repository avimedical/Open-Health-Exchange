"""
Two workers refreshing the same user's Withings token at once.
"""

import threading
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from social_django.models import UserSocialAuth

from ingestors.api_clients import TokenExpiredError, UnifiedHealthDataClient
from ingestors.circuit_breaker import get_withings_circuit_breaker
from ingestors.health_data_constants import DateRange, HealthDataType, Provider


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


@pytest.mark.django_db(transaction=True)
def test_parallel_syncs_refresh_the_token_once():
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
            fetched.append(client.get_health_data(Provider.WITHINGS, HealthDataType.HEART_RATE, "user-1", date_range))
        finally:
            connection.close()

    workers = [threading.Thread(target=sync) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=20)

    assert [len(records) for records in fetched] == [1, 1]
    assert withings.refreshed_with == ["r1"]
    assert UserSocialAuth.objects.get(user=user).extra_data["refresh_token"] == "r2"


def test_refresh_gives_up_before_the_database_drops_the_row_lock():
    waited = []

    def unreachable(address, timeout, *args, **kwargs):
        waited.append(timeout)
        raise TimeoutError

    social_auth = MagicMock(extra_data={"refresh_token": "r1"})

    with patch("urllib3.util.connection.create_connection", unreachable), patch("time.sleep", waited.append):
        with pytest.raises(TokenExpiredError):
            UnifiedHealthDataClient()._refresh_token(social_auth, Provider.WITHINGS)

    # The database ends the holder's session after 30 s; 10 s of those are for reading a late answer
    assert sum(waited) <= 20
