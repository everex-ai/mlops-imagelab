# Copyright (C) CVAT.ai Corporation
#
# SPDX-License-Identifier: MIT

"""Everex: an admin (Beacon's service account) resets another user's password
with PATCH /api/users/{id} {"password": ...}.

Before the fix the field was silently dropped: the API answered 200 and the old
password kept working.

The API tests need the OPA bundle served by a server that runs this source
(see CLAUDE.md, "Running Django tests against uncommitted source").
"""

from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.test import TestCase
from rest_framework import exceptions, status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from cvat.apps.engine.serializers import UserSerializer
from cvat.apps.engine.tests.utils import ApiTestBase, ForceLogin

OLD_PASSWORD = "old-Passw0rd-x9"
NEW_PASSWORD = "new-Passw0rd-k7"


def _make_user(username: str, group: str, **kwargs) -> User:
    user = User.objects.create_user(username=username, password=OLD_PASSWORD, **kwargs)
    user.groups.set([Group.objects.get_or_create(name=group)[0]])
    return user


class AdminPasswordResetAPITestCase(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser(
            username="admin", email="", password=OLD_PASSWORD
        )
        self.admin.groups.set([Group.objects.get_or_create(name="admin")[0]])
        self.worker = _make_user("worker1", "worker")
        self.user = _make_user("user1", "user")
        # is_staff gives the full UserSerializer, but the account is not an admin
        self.staff_user = _make_user("staff1", "user", is_staff=True)

    def _patch(self, actor: User, target: User, data: dict):
        with ForceLogin(actor, self.client):
            return self.client.patch(f"/api/users/{target.id}", data=data, format="json")

    def _password_ok(self, user: User, password: str) -> bool:
        return User.objects.get(id=user.id).check_password(password)

    def test_admin_can_reset_other_user_password(self):
        response = self._patch(self.admin, self.worker, {"password": NEW_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("password", response.data)
        self.assertTrue(self._password_ok(self.worker, NEW_PASSWORD))
        self.assertFalse(self._password_ok(self.worker, OLD_PASSWORD))

    def test_user_can_log_in_with_new_password_after_reset(self):
        self._patch(self.admin, self.worker, {"password": NEW_PASSWORD})

        client = APIClient()
        response = client.post(
            "/api/auth/login",
            data={"username": self.worker.username, "password": NEW_PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = client.post(
            "/api/auth/login",
            data={"username": self.worker.username, "password": OLD_PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_admin_can_reset_password_together_with_other_fields(self):
        response = self._patch(
            self.admin, self.worker, {"first_name": "Renamed", "password": NEW_PASSWORD}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(User.objects.get(id=self.worker.id).first_name, "Renamed")
        self.assertTrue(self._password_ok(self.worker, NEW_PASSWORD))

    def test_weak_password_is_rejected(self):
        for weak_password in ["1234", "12345678901", "qwertyuiop", "worker1x"]:
            with self.subTest(password=weak_password):
                response = self._patch(self.admin, self.worker, {"password": weak_password})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("password", response.data)
                self.assertNotIn(weak_password, str(response.data))
                self.assertTrue(self._password_ok(self.worker, OLD_PASSWORD))

    def test_failed_validation_does_not_apply_other_fields(self):
        response = self._patch(self.admin, self.worker, {"first_name": "X", "password": "1"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(User.objects.get(id=self.worker.id).first_name, "")

    def test_admin_cannot_set_own_password_via_patch(self):
        response = self._patch(self.admin, self.admin, {"password": NEW_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(self._password_ok(self.admin, OLD_PASSWORD))

    def test_staff_non_admin_cannot_reset_other_user_password(self):
        response = self._patch(self.staff_user, self.worker, {"password": NEW_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(self._password_ok(self.worker, OLD_PASSWORD))

    def test_staff_non_admin_cannot_set_own_password_via_patch(self):
        response = self._patch(self.staff_user, self.staff_user, {"password": NEW_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(self._password_ok(self.staff_user, OLD_PASSWORD))

    def test_regular_user_cannot_reset_other_user_password(self):
        response = self._patch(self.user, self.worker, {"password": NEW_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(self._password_ok(self.worker, OLD_PASSWORD))

    def test_regular_user_cannot_set_own_password_via_patch(self):
        response = self._patch(self.user, self.user, {"password": NEW_PASSWORD})

        # non-staff users get BasicUserSerializer, which rejects unknown fields
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self._password_ok(self.user, OLD_PASSWORD))

    def test_password_is_never_returned(self):
        with ForceLogin(self.admin, self.client):
            response = self.client.get(f"/api/users/{self.worker.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("password", response.data)

    def test_reset_revokes_login_tokens_of_target_only(self):
        worker_token = Token.objects.create(user=self.worker)
        admin_token = Token.objects.create(user=self.admin)

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {worker_token.key}")
        self.assertEqual(client.get("/api/users/self").status_code, status.HTTP_200_OK)

        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f"Token {admin_token.key}")
        response = admin_client.patch(
            f"/api/users/{self.worker.id}", data={"password": NEW_PASSWORD}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertFalse(Token.objects.filter(user=self.worker).exists())
        self.assertTrue(Token.objects.filter(key=admin_token.key).exists())
        self.assertEqual(client.get("/api/users/self").status_code, status.HTTP_401_UNAUTHORIZED)

    def test_reset_invalidates_existing_sessions(self):
        session_client = APIClient()
        self.assertTrue(session_client.login(username="worker1", password=OLD_PASSWORD))
        self.assertEqual(session_client.get("/api/users/self").status_code, status.HTTP_200_OK)

        response = self._patch(self.admin, self.worker, {"password": NEW_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(
            session_client.get("/api/users/self").status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_patch_without_password_keeps_password_and_tokens(self):
        token = Token.objects.create(user=self.worker)

        response = self._patch(self.admin, self.worker, {"first_name": "Renamed"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._password_ok(self.worker, OLD_PASSWORD))
        self.assertTrue(Token.objects.filter(key=token.key).exists())


class UserSerializerPasswordGuardTest(TestCase):
    """The serializer refuses the password on its own, without relying on OPA."""

    def setUp(self):
        self.target = User.objects.create_user(username="target", password=OLD_PASSWORD)
        self.actor = User.objects.create_user(username="actor", password=OLD_PASSWORD)

    def _validate(self, request, instance):
        serializer = UserSerializer(
            instance,
            data={"password": NEW_PASSWORD},
            partial=True,
            context={"request": request},
        )
        return serializer.is_valid(raise_exception=True)

    def _request(self, privilege):
        return SimpleNamespace(user=self.actor, iam_context={"privilege": privilege})

    def test_non_admin_privileges_are_refused(self):
        for privilege in [None, "user", "worker", "business"]:
            with self.subTest(privilege=privilege):
                with self.assertRaises(exceptions.PermissionDenied):
                    self._validate(self._request(privilege), self.target)

    def test_no_request_context_is_refused(self):
        serializer = UserSerializer(self.target, data={"password": NEW_PASSWORD}, partial=True)
        with self.assertRaises(exceptions.PermissionDenied):
            serializer.is_valid(raise_exception=True)

    def test_admin_on_self_is_refused(self):
        request = SimpleNamespace(
            user=self.target, iam_context={"privilege": settings.IAM_ADMIN_ROLE}
        )
        with self.assertRaises(exceptions.PermissionDenied):
            self._validate(request, self.target)

    def test_admin_on_other_user_is_accepted(self):
        self.assertTrue(self._validate(self._request(settings.IAM_ADMIN_ROLE), self.target))

    def test_password_field_is_write_only(self):
        self.assertTrue(UserSerializer().fields["password"].write_only)
