"""API tests for per-hypervisor VM include/exclude filters."""

import importlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from werkzeug.security import generate_password_hash
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tuxcmdb-api"), str(ROOT)]

api = importlib.import_module("app")


class HypervisorFilterApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        url = f"sqlite+pysqlite:///{directory.name}/test.db"
        self.engine = api.create_db_engine(url)
        self.addCleanup(self.engine.dispose)
        api.metadata.create_all(self.engine)
        config = Path(directory.name) / "api.yaml"
        config.write_text(yaml.safe_dump({"api": {"database_url": url}}))
        self.client = TestClient(api.create_app(config))
        self.addCleanup(self.client.close)

        with self.engine.begin() as conn:
            conn.execute(api.apiusers.insert().values(
                username="admin", password_hash=generate_password_hash("secret"), is_active=True,
            ))
            self.cluster_id = conn.execute(api.hypervisor_clusters.insert().values(
                name="cluster", cluster_type="vmware", management_hostname="hv.example.test",
                username="operator", password="secret", verify_ssl=True,
            )).inserted_primary_key[0]
        self.client.auth = ("admin", "secret")

        self.vms = [
            {"uuid": "u1", "name": "web-01", "vcpus": 2, "memory_gb": 4, "power_state": "running", "guest_os": "Red Hat Enterprise Linux 9"},
            {"uuid": "u2", "name": "win-01", "vcpus": 4, "memory_gb": 8, "power_state": "running", "guest_os": "Microsoft Windows Server 2022"},
            {"uuid": "u3", "name": "backup-01", "vcpus": 1, "memory_gb": 2, "power_state": "stopped", "guest_os": "Red Hat Enterprise Linux 8"},
        ]
        probe_patch = patch.object(
            api, "probe_hypervisor_connection",
            return_value={"status": "reachable", "vm_count": 3, "cluster_cpus": 8, "cluster_memory_gb": 32, "vms": [dict(vm) for vm in self.vms]},
        )
        self.probe = probe_patch.start()
        self.addCleanup(probe_patch.stop)

    def get_vms(self):
        response = self.client.get(f"/v1/hypervisors/{self.cluster_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["stats"]

    def create_filter(self, filter_type, key, values, expected_status=201):
        response = self.client.post(
            f"/v1/hypervisors/{self.cluster_id}/filters",
            json={"filter_type": filter_type, "key": key, "values": values},
        )
        self.assertEqual(response.status_code, expected_status, response.text)
        return response.json() if expected_status < 300 else None

    def test_no_filters_shows_everything(self):
        stats = self.get_vms()
        self.assertEqual(stats["vm_count"], 3)
        self.assertEqual({vm["name"] for vm in stats["vms"]}, {"web-01", "win-01", "backup-01"})

    def test_exclude_filter_hides_matching_vms(self):
        self.create_filter("exclude", "power_state", ["stopped"])
        stats = self.get_vms()
        self.assertEqual({vm["name"] for vm in stats["vms"]}, {"web-01", "win-01"})
        self.assertEqual(stats["vm_count"], 2)

    def test_include_filter_overrides_matching_exclude(self):
        self.create_filter("exclude", "power_state", ["stopped"])
        self.create_filter("include", "name", ["backup-01"])
        stats = self.get_vms()
        self.assertEqual({vm["name"] for vm in stats["vms"]}, {"web-01", "win-01", "backup-01"})

    def test_include_filter_alone_has_no_effect(self):
        # Includes only re-add hosts an exclude removed; without any exclude,
        # nothing was ever removed, so this is a no-op (not a whitelist).
        self.create_filter("include", "name", ["web-01"])
        stats = self.get_vms()
        self.assertEqual(stats["vm_count"], 3)

    def test_wildcard_value_matching_is_case_insensitive(self):
        self.create_filter("exclude", "guest_os", ["red hat*"])
        stats = self.get_vms()
        self.assertEqual({vm["name"] for vm in stats["vms"]}, {"win-01"})

    def test_multiple_values_on_one_filter_are_ored(self):
        self.create_filter("exclude", "name", ["web-01", "win-01"])
        stats = self.get_vms()
        self.assertEqual({vm["name"] for vm in stats["vms"]}, {"backup-01"})

    def test_list_and_delete_filter(self):
        created = self.create_filter("exclude", "power_state", ["stopped"])
        listed = self.client.get(f"/v1/hypervisors/{self.cluster_id}/filters")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()), 1)
        self.assertEqual(listed.json()[0]["values"], ["stopped"])

        deleted = self.client.delete(f"/v1/hypervisors/{self.cluster_id}/filters/{created['id']}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.client.get(f"/v1/hypervisors/{self.cluster_id}/filters").json(), [])
        self.assertEqual(self.get_vms()["vm_count"], 3)

    def test_unknown_cluster_and_filter_return_404(self):
        self.assertEqual(self.client.get("/v1/hypervisors/99999/filters").status_code, 404)
        self.assertEqual(
            self.client.post("/v1/hypervisors/99999/filters", json={"filter_type": "exclude", "key": "name", "values": ["x"]}).status_code,
            404,
        )
        self.assertEqual(self.client.delete(f"/v1/hypervisors/{self.cluster_id}/filters/99999").status_code, 404)

    def test_empty_values_and_bad_filter_type_are_rejected(self):
        self.assertEqual(self.create_filter("exclude", "name", [], expected_status=422), None)
        self.assertEqual(self.create_filter("bogus", "name", ["x"], expected_status=422), None)

    def test_deleting_cluster_also_deletes_its_filters(self):
        self.create_filter("exclude", "power_state", ["stopped"])
        response = self.client.delete(f"/v1/hypervisors/{self.cluster_id}")
        self.assertEqual(response.status_code, 200, response.text)
        with self.engine.connect() as conn:
            remaining = conn.execute(
                api.select(api.hypervisor_filters.c.id).where(api.hypervisor_filters.c.cluster_id == self.cluster_id)
            ).all()
        self.assertEqual(remaining, [])


if __name__ == "__main__":
    unittest.main()
