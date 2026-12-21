"""
The patient routes serve only the authenticated user, and linking starts from a signed, single-use link.
"""

from django.core import signing
from django.test import Client, TestCase
from freezegun import freeze_time
from rest_framework.test import APIClient
from social_django.models import UserSocialAuth

from base.models import EHRUser, Provider, ProviderLink


class TestPatientScope(TestCase):
    """A caller reads and changes only their own data, whatever ehr_user_id they send."""

    def setUp(self):
        self.patient = EHRUser.objects.create_user(username="patient-a")
        self.other = EHRUser.objects.create_user(username="patient-b")
        withings = Provider.objects.create(name="Withings", provider_type="withings", active=True)
        UserSocialAuth.objects.create(user=self.other, provider="withings", uid="other-withings-id")
        ProviderLink.objects.create(user=self.other, provider=withings, external_user_id="other-withings-id")

        self.anonymous = APIClient()
        self.client_a = APIClient()
        self.client_a.force_authenticate(user=self.patient)

    def test_anonymous_caller_cannot_read_a_patients_providers(self):
        response = self.anonymous.get("/api/base/sync/providers/", {"ehr_user_id": "patient-b"})

        self.assertEqual(response.status_code, 401)

    def test_anonymous_caller_cannot_read_a_patients_sync_status(self):
        response = self.anonymous.get("/api/base/sync/status/", {"ehr_user_id": "patient-b"})

        self.assertEqual(response.status_code, 401)

    def test_anonymous_caller_cannot_read_a_patients_link_status(self):
        response = self.anonymous.get("/api/base/link/withings/status/", {"ehr_user_id": "patient-b"})

        self.assertEqual(response.status_code, 401)

    def test_patient_cannot_read_another_patients_providers(self):
        response = self.client_a.get("/api/base/sync/providers/", {"ehr_user_id": "patient-b"})

        self.assertEqual(response.status_code, 403)

    def test_patient_reads_own_providers_without_sending_an_id(self):
        response = self.client_a.get("/api/base/sync/providers/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["ehr_user_id"], "patient-a")

    def test_patient_reads_own_providers_when_sending_own_id(self):
        response = self.client_a.get("/api/base/sync/providers/", {"ehr_user_id": "patient-a"})

        self.assertEqual(response.status_code, 200)

    def test_anonymous_caller_cannot_unlink_a_patients_wearable(self):
        response = self.anonymous.post("/api/base/link/withings/unlink/", {"ehr_user_id": "patient-b"}, format="json")

        self.assertEqual(response.status_code, 401)
        self.assertTrue(ProviderLink.objects.filter(user=self.other).exists())

    def test_patient_cannot_unlink_another_patients_wearable(self):
        response = self.client_a.post("/api/base/link/withings/unlink/", {"ehr_user_id": "patient-b"}, format="json")

        self.assertEqual(response.status_code, 403)
        self.assertTrue(ProviderLink.objects.filter(user=self.other).exists())

    def test_anonymous_caller_cannot_start_linking_for_a_patient(self):
        browser = Client()

        response = browser.get("/api/base/link/withings/", {"ehr_user_id": "patient-b"})

        self.assertEqual(response.status_code, 401)
        self.assertNotIn("linking_ehr_user_id", browser.session)

    def test_anonymous_caller_cannot_debug_a_patients_withings_subscriptions(self):
        response = self.anonymous.get("/webhooks/debug/withings/subscriptions/", {"user_id": "patient-a"})

        self.assertEqual(response.status_code, 401)

    def test_patient_cannot_debug_withings_subscriptions(self):
        response = self.client_a.get("/webhooks/debug/withings/subscriptions/", {"user_id": "patient-a"})

        self.assertEqual(response.status_code, 403)

    def test_public_routes_stay_public(self):
        self.assertEqual(self.anonymous.get("/api/base/providers/").status_code, 200)
        self.assertEqual(self.anonymous.get("/").status_code, 200)


class TestProviderLinkToken(TestCase):
    """The app gets a signed link for the browser, which carries no bearer token."""

    def setUp(self):
        self.patient = EHRUser.objects.create_user(username="patient-a")
        self.client_a = APIClient()
        self.client_a.force_authenticate(user=self.patient)
        self.browser = Client()

    def _start(self, provider="withings", **body):
        response = self.client_a.post(f"/api/base/link/{provider}/start/", body, format="json")
        self.assertEqual(response.status_code, 200)
        return response.data["path"]

    def test_link_starts_oauth_for_the_patient_who_asked(self):
        path = self._start(success_url="avi://oauth/success", error_url="avi://oauth/error")

        response = self.browser.get(path)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/social/login/withings/")
        session = self.browser.session
        self.assertEqual(session["linking_ehr_user_id"], "patient-a")
        self.assertEqual(session["linking_success_url"], "avi://oauth/success")
        self.assertEqual(session["linking_error_url"], "avi://oauth/error")

    def test_link_works_once(self):
        path = self._start()

        self.assertEqual(self.browser.get(path).status_code, 302)
        self.assertEqual(Client().get(path).status_code, 403)

    def test_link_expires_after_ten_minutes(self):
        with freeze_time("2026-12-21 10:00:00"):
            path = self._start()

        with freeze_time("2026-12-21 10:10:01"):
            self.assertEqual(self.browser.get(path).status_code, 403)

    def test_link_works_only_for_its_provider(self):
        path = self._start("fitbit")

        response = self.browser.get(path.replace("/link/fitbit/", "/link/withings/"))

        self.assertEqual(response.status_code, 403)

    def test_link_token_signed_with_another_key_is_refused(self):
        forged = signing.dumps({"u": "patient-a", "p": "withings", "n": "forged"}, salt="another-salt")

        response = self.browser.get("/api/base/link/withings/", {"link_token": forged})

        self.assertEqual(response.status_code, 403)

    def test_anonymous_caller_gets_no_link(self):
        response = APIClient().post("/api/base/link/withings/start/", {}, format="json")

        self.assertEqual(response.status_code, 401)

    def test_patient_gets_no_link_for_another_patient(self):
        response = self.client_a.post("/api/base/link/withings/start/", {"ehr_user_id": "patient-b"}, format="json")

        self.assertEqual(response.status_code, 403)
