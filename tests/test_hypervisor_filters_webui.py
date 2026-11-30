"""Webui rendering tests for the hypervisor Filters UI and VM power/OS columns."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tuxcmdb-webui"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tuxcmdb_webui.settings")

import django
django.setup()

from django.test import Client, TestCase

from webui import views


CLUSTER = {
    "id": 1, "name": "vmware-prod", "cluster_type": "vmware",
    "management_hostname": "vc.example.test", "username": "operator",
    "attribute_id": None, "attribute_name": None, "verify_ssl": True,
    "stats": {
        "vm_count": 2, "cluster_cpus": 16, "cluster_memory_gb": 128,
        "vms": [
            {"uuid": "u1", "name": "web-01", "vcpus": 2, "memory_gb": 4, "power_state": "running", "guest_os": "Red Hat Enterprise Linux 9"},
            {"uuid": "u2", "name": "win-01", "vcpus": 4, "memory_gb": 8, "power_state": "stopped", "guest_os": "Microsoft Windows Server 2022"},
        ],
    },
}
FILTERS = [{"id": 5, "cluster_id": 1, "filter_type": "exclude", "key": "power_state", "values": ["stopped"]}]


class HypervisorFiltersWebuiTests(TestCase):
    def setUp(self):
        self.client = Client()
        session = self.client.session
        session["api_username"] = "admin"
        session["api_password"] = "secret"
        session["api_readonly"] = False
        session.save()

    def test_detail_page_renders_filters_and_vm_columns(self):
        with patch.object(views, "get_hypervisor_cluster", return_value=CLUSTER), \
                patch.object(views, "list_hypervisor_filters", return_value=FILTERS), \
                patch.object(views, "api_request", return_value=[]):
            response = self.client.get("/hypervisors/1/")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Filters (1)", html)
        self.assertIn("Power State", html)
        self.assertIn("Guest OS", html)
        self.assertIn("Red Hat Enterprise Linux 9", html)
        self.assertIn("hypervisorFiltersModal", html)

    def test_virtual_machines_list_renders_vm_columns(self):
        with patch.object(views, "get_hypervisor_cluster", return_value=CLUSTER), \
                patch.object(views, "api_request", side_effect=lambda *a, **k: [CLUSTER] if a[3] == "/v1/hypervisors" else []):
            response = self.client.get("/virtual-machines/")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Power State", html)
        self.assertIn("Guest OS", html)
        self.assertIn("Mapped to Asset", html)
        self.assertIn("Not mapped", html)
        self.assertIn("Microsoft Windows Server 2022", html)
        self.assertIn("Export CSV", html)

    def test_virtual_machines_list_renders_mapped_asset_link(self):
        mapped_cluster = {**CLUSTER, "attribute_name": "uuid"}
        assets = [{"id": 9, "assetname": "web-asset", "attributes": [{"name": "uuid", "value": "u1"}]}]
        with patch.object(views, "get_hypervisor_cluster", return_value=mapped_cluster), \
                patch.object(views, "api_request", side_effect=lambda *a, **k:
                             [mapped_cluster] if a[3] == "/v1/hypervisors" else assets):
            response = self.client.get("/virtual-machines/")
        html = response.content.decode()
        self.assertIn("web-asset", html)

    def test_virtual_machines_export_returns_csv(self):
        with patch.object(views, "get_hypervisor_cluster", return_value=CLUSTER), \
                patch.object(views, "api_request", side_effect=lambda *a, **k: [CLUSTER] if a[3] == "/v1/hypervisors" else []):
            response = self.client.get("/virtual-machines/export/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn("attachment;", response["Content-Disposition"])
        body = response.content.decode()
        self.assertIn("cluster,name,vcpus,memory_gb,mapped_asset,power_state,guest_os,uuid", body)
        self.assertIn("web-01", body)
        self.assertIn("win-01", body)

    def test_create_filter_view_calls_service_and_redirects(self):
        with patch.object(views, "create_hypervisor_filter") as create_mock:
            response = self.client.post(
                "/hypervisors/1/filters/add/",
                {"filter_type": "exclude", "key": "power_state", "values": ["stopped"]},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/hypervisors/1/")
        create_mock.assert_called_once_with(
            "admin", "secret", 1,
            {"filter_type": "exclude", "key": "power_state", "values": ["stopped"]},
        )

    def test_create_filter_requires_key_and_values(self):
        with patch.object(views, "create_hypervisor_filter") as create_mock:
            response = self.client.post("/hypervisors/1/filters/add/", {"filter_type": "exclude", "key": ""})
        self.assertEqual(response.status_code, 302)
        create_mock.assert_not_called()

    def test_delete_filter_view_calls_service_and_redirects(self):
        with patch.object(views, "delete_hypervisor_filter") as delete_mock:
            response = self.client.post("/hypervisors/1/filters/5/delete/")
        self.assertEqual(response.status_code, 302)
        delete_mock.assert_called_once_with("admin", "secret", 1, 5)

    def test_readonly_user_cannot_add_or_delete_filters(self):
        session = self.client.session
        session["api_readonly"] = True
        session.save()
        with patch.object(views, "create_hypervisor_filter") as create_mock, \
                patch.object(views, "delete_hypervisor_filter") as delete_mock:
            self.client.post("/hypervisors/1/filters/add/", {"filter_type": "exclude", "key": "name", "values": ["x"]})
            self.client.post("/hypervisors/1/filters/5/delete/")
        create_mock.assert_not_called()
        delete_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
