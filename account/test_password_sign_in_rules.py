"""login/ and obtain-token/ share their token exchange but not their eligibility rules."""
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt import serializers as simplejwt_serializers
from rest_framework_simplejwt.settings import APISettings, DEFAULTS, IMPORT_STRINGS
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

User = get_user_model()
LOGIN = "/api/account/login/"
OBTAIN = "/api/account/obtain-token/"
EMAIL = "rules@example.com"
PASSWORD = "CorrectPassword123!"
LOGIN_INVALID = (401, {"errors": {"non_field_errors": ["Invalid Email or Password"]}})
LOGIN_UNVERIFIED = (403, {"errors": {"non_field_errors": ["Please verify your email before logging in."]}})
OBTAIN_REFUSED = (401, {"detail": "No active account found with the given credentials"})


@override_settings(
    ENVIRONMENT="production", PASSWORD_HASHERS=["django.contrib.auth.hashers.PBKDF2PasswordHasher"]
)
class PasswordSignInRulesTests(APITestCase):
    def make_user(self, *, active=True, verified=True):
        User.objects.filter(email=EMAIL).delete()
        user = User.objects.create_user(email=EMAIL, name="Rules", password=PASSWORD)
        User.objects.filter(pk=user.pk).update(is_active=active, is_verified=verified)

    def outdate_hash(self):
        weak = PBKDF2PasswordHasher().encode(PASSWORD, "somesaltsomesalt", iterations=1000)
        User.objects.filter(email=EMAIL).update(password=weak)
        return weak

    def post(self, endpoint, password=PASSWORD, email=EMAIL):
        response = self.client.post(endpoint, {"email": email, "password": password}, format="json")
        return response.status_code, response.json()

    def hashes_during(self, *args, **kwargs):
        encode = PBKDF2PasswordHasher.encode
        with patch.object(PBKDF2PasswordHasher, "encode", autospec=True, side_effect=encode) as counted:
            self.post(*args, **kwargs)
        return counted.call_count

    def test_wrong_credentials(self):
        self.make_user()
        for wrong in ({"password": "nope"}, {"email": "nobody@example.com"}):
            with self.subTest(wrong):
                self.assertEqual(self.post(LOGIN, **wrong), LOGIN_INVALID)
                self.assertEqual(self.post(OBTAIN, **wrong), OBTAIN_REFUSED)
        self.assertFalse(OutstandingToken.objects.exists())

    def test_eligibility_in_production(self):
        for active, verified, login_refusal, obtain_refusal in (
            (True, True, None, None),
            (True, False, LOGIN_UNVERIFIED, None),
            (False, True, LOGIN_UNVERIFIED, OBTAIN_REFUSED),
            (False, False, LOGIN_UNVERIFIED, OBTAIN_REFUSED),
        ):
            for endpoint, refusal in ((LOGIN, login_refusal), (OBTAIN, obtain_refusal)):
                with self.subTest(endpoint=endpoint, active=active, verified=verified):
                    self.make_user(active=active, verified=verified)
                    before = OutstandingToken.objects.count()
                    result = self.post(endpoint)
                    self.assertEqual(result if refusal else result[0], refusal or 200)
                    self.assertEqual(OutstandingToken.objects.count() - before, 0 if refusal else 1)
                    user = User.objects.get(email=EMAIL)
                    self.assertEqual((user.is_active, user.is_verified), (active, verified))

    @override_settings(ENVIRONMENT="development")
    def test_only_login_verifies_accounts_outside_production(self):
        self.make_user(active=False, verified=False)
        self.assertEqual(self.post(OBTAIN), OBTAIN_REFUSED)
        self.assertEqual(self.post(LOGIN)[0], 200)
        user = User.objects.get(email=EMAIL)
        self.assertEqual((user.is_active, user.is_verified), (True, True))

    def test_obtain_token_hashes_once_whatever_the_reason_for_refusal(self):
        self.make_user()
        self.assertEqual(self.hashes_during(OBTAIN, password="nope"), 1)
        self.assertEqual(self.hashes_during(OBTAIN, email="nobody@example.com"), 1)
        self.make_user(active=False)
        self.assertEqual(self.hashes_during(OBTAIN), 1)

    def test_an_outdated_hash_is_upgraded_only_by_the_right_password(self):
        for endpoint, verified, expected in ((LOGIN, True, 200), (LOGIN, False, 403), (OBTAIN, True, 200)):
            with self.subTest(endpoint=endpoint, verified=verified):
                self.make_user(verified=verified)
                weak = self.outdate_hash()
                self.assertEqual(self.post(endpoint, password="nope")[0], 401)
                self.assertEqual(User.objects.get(email=EMAIL).password, weak)
                self.assertEqual(self.post(endpoint)[0], expected)
                upgraded = User.objects.get(email=EMAIL).password
                self.assertFalse(PBKDF2PasswordHasher().must_update(upgraded))
                self.assertEqual(self.post(endpoint)[0], expected)

    def test_only_obtain_token_records_last_login_and_only_when_enabled(self):
        enabled = APISettings({**settings.SIMPLE_JWT, "UPDATE_LAST_LOGIN": True}, DEFAULTS, IMPORT_STRINGS)
        self.make_user()
        self.assertEqual(self.post(OBTAIN)[0], 200)
        with patch.object(simplejwt_serializers, "api_settings", enabled):
            self.assertEqual(self.post(LOGIN)[0], 200)
            self.assertIsNone(User.objects.get(email=EMAIL).last_login)
            self.assertEqual(self.post(OBTAIN)[0], 200)
        self.assertIsNotNone(User.objects.get(email=EMAIL).last_login)
