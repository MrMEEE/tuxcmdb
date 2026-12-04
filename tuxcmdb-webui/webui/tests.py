from __future__ import annotations

import json
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse

from .models import AssetListPreference


class AssetListFieldsTests(TestCase):
    attribute_catalog = [
        {"id": 1, "name": "cpus"},
        {"id": 2, "name": "memory_gb"},
        {"id": 3, "name": "assetname"},
    ]

    @staticmethod
    def _login(client: Client, username: str, readonly: bool = False) -> None:
        session = client.session
        session["api_username"] = username
        session["api_password"] = "test-password"
        session["api_readonly"] = readonly
        session.save()

    def _api_request(self, _username, _password, method, path, **_kwargs):
        if method == "GET" and path == "/v1/attributes":
            return self.attribute_catalog
        if method == "GET" and path == "/v1/operatingsystems":
            return []
        if method == "GET" and path == "/v1/assets/merge-candidates":
            return []
        if method == "GET" and path == "/v1/assets":
            return [
                {
                    "id": 21,
                    "assetname": "test-host",
                    "approved": 2,
                    "active": True,
                    "attributes": [
                        {"name": "cpus", "value": "8"},
                        {"name": "memory_gb", "value": None},
                    ],
                }
            ]
        raise AssertionError(f"Unexpected API request: {method} {path}")

    def test_readonly_user_can_save_fields_and_fields_are_account_scoped(self):
        alice = Client()
        self._login(alice, "alice", readonly=True)
        bob = Client()
        self._login(bob, "bob")

        with patch("webui.views.api_request", side_effect=self._api_request), patch(
            "webui.views._get_vm_mappings", return_value={}
        ):
            response = alice.post(
                reverse("assets"),
                {"action": "save-fields", "selected_fields": ["memory_gb", "cpus", "memory_gb"]},
            )
            self.assertEqual(response.status_code, 302)

            response = bob.get(reverse("assets"))
            self.assertEqual(response.status_code, 200)

        self.assertEqual(
            AssetListPreference.objects.get(username="alice").selected_attributes,
            ["memory_gb", "cpus"],
        )
        self.assertFalse(AssetListPreference.objects.filter(username="bob").exists())
        page = response.content.decode()
        self.assertNotIn("<th>memory_gb</th>", page)

    def test_saved_fields_render_dynamic_columns_and_null_as_dash(self):
        AssetListPreference.objects.create(username="alice", selected_attributes=["memory_gb", "cpus"])
        client = Client()
        self._login(client, "alice")

        with patch("webui.views.api_request", side_effect=self._api_request), patch(
            "webui.views._get_vm_mappings", return_value={}
        ):
            response = client.get(reverse("assets"))

        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertIn("<th>memory_gb</th>", page)
        self.assertIn("<th>cpus</th>", page)
        self.assertIn("<td>-</td>", page)
        self.assertIn("<td>8</td>", page)

    def test_fixed_or_unknown_fields_are_rejected_without_changing_saved_preference(self):
        preference = AssetListPreference.objects.create(username="alice", selected_attributes=["cpus"])
        client = Client()
        self._login(client, "alice", readonly=True)

        with patch("webui.views.api_request", side_effect=self._api_request), patch(
            "webui.views._get_vm_mappings", return_value={}
        ):
            response = client.post(
                reverse("assets"),
                {"action": "save-fields", "selected_fields": ["approved"]},
                follow=True,
            )
        self.assertEqual(response.status_code, 200)
        preference.refresh_from_db()
        self.assertEqual(preference.selected_attributes, ["cpus"])
        self.assertContains(response, "fixed asset-list field")

        with patch("webui.views.api_request", side_effect=self._api_request), patch(
            "webui.views._get_vm_mappings", return_value={}
        ):
            response = client.post(
                reverse("assets"),
                {"action": "save-fields", "selected_fields": ["does-not-exist"]},
                follow=True,
            )
        preference.refresh_from_db()
        self.assertEqual(preference.selected_attributes, ["cpus"])
        self.assertContains(response, "Unknown attribute")

    def test_custom_columns_are_sortable(self):
        AssetListPreference.objects.create(username="alice", selected_attributes=["memory_gb"])
        client = Client()
        self._login(client, "alice")

        def api_request(_username, _password, method, path, **_kwargs):
            if method == "GET" and path == "/v1/attributes":
                return self.attribute_catalog
            if method == "GET" and path == "/v1/datatypes":
                return []
            if method == "GET" and path == "/v1/operatingsystems":
                return []
            if method == "GET" and path == "/v1/assets/merge-candidates":
                return []
            if method == "GET" and path == "/v1/assets":
                return [
                    {"id": 1, "assetname": "b-host", "approved": 2, "active": True,
                     "attributes": [{"name": "memory_gb", "value": "32"}]},
                    {"id": 2, "assetname": "a-host", "approved": 2, "active": True,
                     "attributes": [{"name": "memory_gb", "value": "16"}]},
                ]
            raise AssertionError(f"Unexpected API request: {method} {path}")

        with patch("webui.views.api_request", side_effect=api_request), patch(
            "webui.views._get_vm_mappings", return_value={}
        ):
            response = client.get(reverse("assets"), {"sort_by": "memory_gb", "sort_dir": "asc"})
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertIn('data-sort-field="memory_gb"', page)
        self.assertLess(page.find("a-host"), page.find("b-host"))


class _FakeLdapSource:
    def __init__(self, id_, name):
        self.id = id_
        self.name = name


class ExternalDatasourceWebUiTests(TestCase):
    @staticmethod
    def _login(client: Client, username: str, readonly: bool = False) -> None:
        session = client.session
        session["api_username"] = username
        session["api_password"] = "test-password"
        session["api_readonly"] = readonly
        session.save()

    def setUp(self):
        self.client_ = Client()
        self._login(self.client_, "alice")
        self.datasources = [
            {
                "id": 1, "name": "regions", "source_type": "url", "cache_ttl_seconds": 300,
                "config": {"url": "https://example.test/regions", "verify_ssl": True},
                "cached_values": ["a", "b"], "cached_at": None, "last_error": None,
                "created_at": None, "changed_at": None,
            },
            {
                "id": 2, "name": "departments", "source_type": "ldap", "cache_ttl_seconds": 300,
                "config": {
                    "hostname": "dc.example.test", "port": 389, "protocol": "ldap", "verify_certs": True,
                    "bind_dn": None, "bind_password_set": False, "base_dn": "dc=example,dc=test",
                    "ldap_filter": "(objectClass=person)", "attribute": "department",
                },
                "cached_values": None, "cached_at": None, "last_error": "connection failed",
                "created_at": None, "changed_at": None,
            },
        ]

    def _api_request(self, _username, _password, method, path, payload=None, **_kwargs):
        if method == "GET" and path == "/v1/external-datasources":
            return self.datasources
        if method == "GET" and path.startswith("/v1/external-datasources/"):
            datasource_id = int(path.rsplit("/", 1)[-1])
            return next(item for item in self.datasources if item["id"] == datasource_id)
        if method == "POST" and path == "/v1/external-datasources":
            self.last_create_payload = payload
            return {**payload, "id": 99}
        if method == "PATCH" and path.startswith("/v1/external-datasources/"):
            self.last_update_payload = payload
            return payload
        if method == "DELETE" and path.startswith("/v1/external-datasources/"):
            self.last_deleted_id = path.rsplit("/", 1)[-1]
            return None
        if method == "POST" and path.endswith("/refresh"):
            self.last_refreshed_id = path.split("/")[-2]
            return None
        if method == "POST" and path == "/v1/external-datasources/ldap-attributes":
            self.last_ldap_attributes_payload = payload
            return ["mail", "sn"]
        raise AssertionError(f"Unexpected API request: {method} {path}")

    def test_list_view_renders(self):
        with patch("webui.views.api_request", side_effect=self._api_request):
            response = self.client_.get(reverse("external-datasources"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "regions")
        self.assertContains(response, "departments")

    def test_create_url_datasource(self):
        with patch("webui.views.api_request", side_effect=self._api_request), patch(
            "webui.views.list_ldap_sources", return_value=[]
        ):
            response = self.client_.post(
                reverse("external-datasource-create"),
                {
                    "name": "new-source", "source_type": "url", "cache_ttl_seconds": "300",
                    "url": "https://example.test/values", "verify_ssl": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.last_create_payload["name"], "new-source")
        self.assertEqual(self.last_create_payload["url"], "https://example.test/values")

    def test_edit_view_prefills_ldap_config(self):
        with patch("webui.views.api_request", side_effect=self._api_request), patch(
            "webui.views.list_ldap_sources", return_value=[_FakeLdapSource(5, "corp-ad")]
        ):
            response = self.client_.get(reverse("external-datasource-edit", args=[2]))
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertIn("dc.example.test", page)
        self.assertIn("department", page)

    def test_delete_requires_write_access(self):
        self._login(self.client_, "alice", readonly=True)
        with patch("webui.views.api_request", side_effect=self._api_request):
            response = self.client_.post(reverse("external-datasource-delete", args=[1]), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(hasattr(self, "last_deleted_id"))

    def test_delete_and_refresh(self):
        with patch("webui.views.api_request", side_effect=self._api_request):
            response = self.client_.post(reverse("external-datasource-delete", args=[1]))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.last_deleted_id, "1")

            response = self.client_.post(reverse("external-datasource-refresh", args=[2]))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.last_refreshed_id, "2")

    def test_ldap_attribute_discovery_endpoint(self):
        with patch("webui.views.api_request", side_effect=self._api_request):
            response = self.client_.post(
                reverse("external-datasource-ldap-attributes"),
                data=json.dumps({"ldap_hostname": "dc.example.test", "ldap_base_dn": "dc=example,dc=test"}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["attributes"], ["mail", "sn"])

    def test_ldap_attribute_discovery_blocked_for_readonly(self):
        self._login(self.client_, "alice", readonly=True)
        response = self.client_.post(
            reverse("external-datasource-ldap-attributes"),
            data=json.dumps({"ldap_hostname": "dc.example.test", "ldap_base_dn": "dc=example,dc=test"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_datatype_form_includes_external_datasource_mode(self):
        def api_request_side_effect(_username, _password, method, path, **_kwargs):
            if path == "/v1/datatypes/builtin-validators":
                return ["ipv4"]
            if path == "/v1/external-datasources":
                return self.datasources
            if path == "/v1/datatypes":
                return []
            raise AssertionError(f"Unexpected API request: {method} {path}")

        with patch("webui.views.api_request", side_effect=api_request_side_effect):
            response = self.client_.get(reverse("datatypes"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "External datasource")

