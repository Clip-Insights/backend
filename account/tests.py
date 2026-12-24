from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework import status
from rest_framework_simplejwt.tokens import RefreshToken

User = get_user_model()


class AccountTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="test@example.com",
            name="Test User",
            password="testpassword123"
        )
        self.user.is_active = True
        self.user.is_verified = True
        self.user.save(update_fields=["is_active", "is_verified"])
        self.login_url = "/api/account/login/"
        self.register_url = "/api/account/signup/"
        self.profile_url = "/api/account/profile/"
        self.change_password_url = "/api/account/change-password/"
        self.reset_password_url = "/api/account/reset-password/"
        self.logout_url = "/api/account/logout/"

        self.tokens = RefreshToken.for_user(self.user)
        self.auth_headers = {
            "HTTP_AUTHORIZATION": f"Bearer {self.tokens.access_token}"
        }

    def test_user_registration(self):
        data = {
            "email": "newuser@example.com",
            "name": "New User",
            "password": "newpassword123"
        }
        response = self.client.post(self.register_url, data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("token", response.data)

    def test_registration_keeps_a_given_name(self):
        response = self.client.post(self.register_url, {
            "email": "named@example.com", "name": "  Ada Lovelace ", "password": "newpassword123",
        })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.get(email="named@example.com").name, "Ada Lovelace")

    def test_registration_without_a_name_uses_the_email_prefix(self):
        response = self.client.post(self.register_url, {
            "email": "no.name+tag@example.com", "password": "newpassword123",
        })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.get(email="no.name+tag@example.com").name, "no.name+tag")

    def test_registration_with_a_blank_name_uses_the_email_prefix(self):
        for blank in ("", "   "):
            email = f"blank{len(blank)}@example.com"
            response = self.client.post(self.register_url, {
                "email": email, "name": blank, "password": "newpassword123",
            })
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(User.objects.get(email=email).name, f"blank{len(blank)}")

    def test_registration_still_rejects_a_taken_email(self):
        response = self.client.post(self.register_url, {
            "email": "test@example.com", "password": "newpassword123",
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    @override_settings(ENVIRONMENT="production")
    def test_nameless_registration_sends_a_verification_email_greeting_the_derived_name(self):
        with patch("account.utils.get_email") as get_email:
            response = self.client.post(self.register_url, {
                "email": "verify.me@example.com", "password": "newpassword123",
            })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="verify.me@example.com")
        self.assertFalse(user.is_active)
        sent = get_email.return_value.send.call_args
        self.assertIsNotNone(sent, "verification email was not sent")
        self.assertIn("Dear verify.me,", str(sent))
        self.assertIn("/verify-email/", str(sent))

    def test_user_login(self):
        data = {"email": "test@example.com", "password": "testpassword123"}
        response = self.client.post(self.login_url, data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("token", response.data)

    def test_login_auto_verifies_in_non_production(self):
        unverified = User.objects.create_user(
            email="unverified@example.com",
            name="Unverified",
            password="testpassword123",
        )
        self.assertFalse(unverified.is_active)
        self.assertFalse(unverified.is_verified)

        response = self.client.post(
            self.login_url,
            {"email": "unverified@example.com", "password": "testpassword123"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("token", response.data)

        unverified.refresh_from_db()
        self.assertTrue(unverified.is_active)
        self.assertTrue(unverified.is_verified)

    def test_login_rejects_bad_password(self):
        response = self.client.post(
            self.login_url,
            {"email": "test@example.com", "password": "wrong"},
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_user_profile_access(self):
        response = self.client.get(self.profile_url, **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "test@example.com")

    def test_profile_name_can_be_changed(self):
        response = self.client.patch(
            self.profile_url, {"name": "  Ada Lovelace  "}, format="json", **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Ada Lovelace")
        self.user.refresh_from_db()
        self.assertEqual(self.user.name, "Ada Lovelace")

    def test_profile_name_cannot_be_blank(self):
        response = self.client.patch(
            self.profile_url, {"name": "   "}, format="json", **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_profile_update_ignores_email(self):
        response = self.client.patch(
            self.profile_url, {"name": "Ada", "email": "other@example.com"}, format="json", **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "test@example.com")

    def test_profile_update_requires_sign_in(self):
        response = self.client.patch(self.profile_url, {"name": "Ada"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_change_password(self):
        data = {"password": "newpassword123"}
        response = self.client.post(
            self.change_password_url, data, **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_password_reset_rejects_a_non_utf8_user_id(self):
        response = self.client.post(
            f"{self.reset_password_url}_w/invalid/", {"password": "newpassword123"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("testpassword123"))

    def test_password_reset_request(self):
        data = {"email": "test@example.com"}
        response = self.client.post(self.reset_password_url, data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_logout(self):
        data = {"refresh": str(self.tokens)}
        response = self.client.post(self.logout_url, data, **self.auth_headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
