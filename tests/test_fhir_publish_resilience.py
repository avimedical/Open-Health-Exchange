"""
Publishing readings while the FHIR server cannot be reached.
"""

import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import requests
from django.contrib.auth import get_user_model

from ingestors.health_data_constants import HealthDataRecord, HealthDataType, Provider
from ingestors.health_data_tasks import sync_user_health_data_realtime
from open_health_exchange.settings import HUEY
from publishers.fhir.client import FHIRClient


class CountingFHIRServer(ThreadingHTTPServer):
    connections = 0

    def get_request(self):
        self.connections += 1
        return super().get_request()


class EmptyBundle(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = b'{"resourceType": "Bundle", "total": 0}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_one_connection_for_all_readings():
    server = CountingFHIRServer(("127.0.0.1", 0), EmptyBundle)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = FHIRClient(f"http://127.0.0.1:{server.server_port}/fhir", "token", "Authorization")
        for reading in range(5):
            client.find_resource_by_identifier("Observation", "https://test.com", str(reading))
    finally:
        server.shutdown()
        server.server_close()

    assert server.connections == 1


def fhir_response(status, body=b"{}"):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "outcomes, retried",
    [
        ([400], False),
        ([422], False),
        ([429], True),
        ([503], True),
        ([requests.exceptions.ReadTimeout], True),
        ([requests.exceptions.ConnectionError], True),
        ([400, 503], True),
        ([503, 422], True),
    ],
)
def test_sync_is_retried_only_for_errors_that_can_go_away(settings, outcomes, retried):
    settings.FHIR_BASE_URL = "https://fhir.invalid/fhir"
    settings.FHIR_AUTH_TOKEN_VALUE = "token"
    get_user_model().objects.create(username="user-1")
    readings = [
        HealthDataRecord(
            provider=Provider.WITHINGS,
            user_id="user-1",
            data_type=HealthDataType.HEART_RATE,
            timestamp=datetime(2023, 11, 14, hour, tzinfo=UTC),
            value=70.0,
            unit="bpm",
        )
        for hour in range(len(outcomes))
    ]
    creates = iter(outcomes)

    def fhir(method, url, **kwargs):
        if method.upper() == "GET":
            return fhir_response(200, b'{"resourceType": "Bundle", "total": 0}')
        outcome = next(creates)
        if isinstance(outcome, int):
            return fhir_response(outcome)
        raise outcome

    HUEY.flush()
    with (
        patch("ingestors.health_data_service.HealthDataSyncService._fetch_health_data", return_value=readings),
        patch("requests.sessions.Session.request", side_effect=fhir),
    ):
        result = HUEY.execute(sync_user_health_data_realtime.s("user-1", "withings", [HealthDataType.HEART_RATE.value]))
    scheduled = HUEY.scheduled_count()
    HUEY.flush()

    assert scheduled == int(retried)
    if not retried:
        assert len(result["errors"]) == 1


@pytest.mark.django_db(transaction=True)
def test_sync_is_retried_when_fhir_cannot_be_reached(settings):
    settings.FHIR_BASE_URL = "https://fhir.invalid/fhir"
    settings.FHIR_AUTH_TOKEN_VALUE = "token"
    get_user_model().objects.create(username="user-1")
    reading = HealthDataRecord(
        provider=Provider.WITHINGS,
        user_id="user-1",
        data_type=HealthDataType.HEART_RATE,
        timestamp=datetime(2023, 11, 14, tzinfo=UTC),
        value=70.0,
        unit="bpm",
    )
    HUEY.flush()

    with (
        patch("ingestors.health_data_service.HealthDataSyncService._fetch_health_data", return_value=[reading]),
        patch("requests.sessions.Session.request", side_effect=requests.exceptions.ConnectTimeout) as fhir,
    ):
        HUEY.execute(sync_user_health_data_realtime.s("user-1", "withings", [HealthDataType.HEART_RATE.value]))

    methods = [call.kwargs.get("method") or call.args[0] for call in fhir.call_args_list]
    assert [method.upper() for method in methods] == ["GET"], "nothing is created unchecked"
    assert HUEY.scheduled_count() == 1
    HUEY.flush()
