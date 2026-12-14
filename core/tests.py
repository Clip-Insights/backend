"""Smoke tests for the health-check endpoint and JSON request body limits."""
from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.test import SimpleTestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from rest_framework.test import APITestCase


class HealthCheckTests(APITestCase):
    def test_health_returns_healthy(self):
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "healthy")
        self.assertIn("version", data)


class JSONRequestBodyLimitTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def make_request(self, value):
        raw_request = self.factory.post("/", {"value": value}, format="json")
        return Request(raw_request, parsers=[JSONParser()])

    def test_five_megabyte_json_body_parses(self):
        request = self.make_request("x" * (5 * 1024 * 1024))

        self.assertEqual(len(request.data["value"]), 5 * 1024 * 1024)

    def test_json_body_over_configured_limit_raises(self):
        request = self.make_request("x" * (settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1))

        with self.assertRaises(RequestDataTooBig):
            request.data


class DatabasePoolSettingsTests(SimpleTestCase):
    def test_pool_configured_and_conn_max_age_zero(self):
        db = settings.DATABASES["default"]

        self.assertEqual(db["CONN_MAX_AGE"], 0)
        self.assertGreaterEqual(db["OPTIONS"]["pool"]["max_size"], db["OPTIONS"]["pool"]["min_size"])
