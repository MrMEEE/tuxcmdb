"""API tests for the External Datasources feature (URL/file/script/LDAP allowed-value sources)."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from werkzeug.security import generate_password_hash
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tuxcmdb-api"))
sys.path.insert(0, str(ROOT))
api = importlib.import_module("app")


class ExternalDatasourceApiTests(unittest.TestCase):
    allow_scripts = False

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "test.db"
        self.database_url = f"sqlite+pysqlite:///{self.database_path}"
        self.config_path = Path(self.temp_dir.name) / "api.yaml"
        self.config_path.write_text(
            yaml.safe_dump({"api": {
                "database_url": self.database_url,
                "allow_external_datasource_scripts": self.allow_scripts,
            }}),
            encoding="utf-8",
        )

        alembic_config = Config(str(ROOT / "alembic.ini"))
        alembic_config.set_main_option("script_location", str(ROOT / "alembic"))
        previous_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = self.database_url
        try:
            command.upgrade(alembic_config, "head")
        finally:
            if previous_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = previous_url

        self.engine = api.create_db_engine(self.database_url)
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as conn:
            conn.execute(api.apiusers.insert().values(
                username="admin", password_hash=generate_password_hash("secret"), is_active=True,
            ))
        self.client = TestClient(api.create_app(self.config_path))
        self.addCleanup(self.client.close)
        self.client.auth = ("admin", "secret")

    def create_datasource(self, payload, expected_status=201):
        response = self.client.post("/v1/external-datasources", json=payload)
        self.assertEqual(response.status_code, expected_status, response.text)
        return response.json() if expected_status < 300 else None


class UrlFileScriptDatasourceTests(ExternalDatasourceApiTests):
    allow_scripts = True

    def test_url_datasource_fetches_and_caches_values(self):
        with patch.object(api.requests, "get") as mock_get:
            mock_get.return_value.text = '["Alpha", "Beta", "Beta"]'
            mock_get.return_value.raise_for_status = lambda: None
            created = self.create_datasource({
                "name": "regions", "source_type": "url", "url": "https://example.test/values.json",
            })
        self.assertEqual(created["cached_values"], ["Alpha", "Beta"])
        self.assertIsNone(created["last_error"])

    def test_url_datasource_fetch_failure_is_recorded_not_fatal(self):
        with patch.object(api.requests, "get", side_effect=api.requests.ConnectionError("boom")):
            created = self.create_datasource({
                "name": "regions", "source_type": "url", "url": "https://example.test/values.json",
            })
        self.assertIsNone(created["cached_values"])
        self.assertIn("boom", created["last_error"])

    def test_file_datasource_reads_newline_list(self):
        file_path = Path(self.temp_dir.name) / "values.txt"
        file_path.write_text("one\ntwo\n\nthree\n", encoding="utf-8")
        created = self.create_datasource({
            "name": "numbers", "source_type": "file", "file_path": str(file_path),
        })
        self.assertEqual(created["cached_values"], ["one", "two", "three"])

    def test_script_datasource_runs_python_inline(self):
        created = self.create_datasource({
            "name": "script-src", "source_type": "script",
            "script_interpreter": "python", "script_mode": "inline",
            "script_code": "print('a')\nprint('b')\n",
        })
        self.assertEqual(created["cached_values"], ["a", "b"])

    def test_script_datasource_failure_is_recorded(self):
        created = self.create_datasource({
            "name": "script-src", "source_type": "script",
            "script_interpreter": "python", "script_mode": "inline",
            "script_code": "import sys\nsys.exit(1)\n",
        })
        self.assertIsNone(created["cached_values"])
        self.assertIsNotNone(created["last_error"])

    def test_refresh_endpoint_forces_refetch(self):
        with patch.object(api.requests, "get") as mock_get:
            mock_get.return_value.text = "one\n"
            mock_get.return_value.raise_for_status = lambda: None
            created = self.create_datasource({
                "name": "regions", "source_type": "url", "url": "https://example.test/values.txt",
                "cache_ttl_seconds": 3600,
            })
            mock_get.return_value.text = "one\ntwo\n"
            response = self.client.post(f"/v1/external-datasources/{created['id']}/refresh")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cached_values"], ["one", "two"])

    def test_delete_blocked_while_in_use_by_a_datatype(self):
        with patch.object(api.requests, "get") as mock_get:
            mock_get.return_value.text = "one\n"
            mock_get.return_value.raise_for_status = lambda: None
            created = self.create_datasource({
                "name": "regions", "source_type": "url", "url": "https://example.test/values.txt",
            })
        self.client.post("/v1/datatypes", json={"name": "region", "external_datasource_id": created["id"]})
        response = self.client.delete(f"/v1/external-datasources/{created['id']}")
        self.assertEqual(response.status_code, 409)

    def test_bad_values_are_rejected(self):
        self.assertEqual(self.create_datasource({"name": "x", "source_type": "url"}, expected_status=422), None)
        self.assertEqual(
            self.create_datasource({"name": "x", "source_type": "script", "script_interpreter": "python"}, expected_status=422),
            None,
        )

    def test_duplicate_name_is_rejected(self):
        with patch.object(api.requests, "get") as mock_get:
            mock_get.return_value.text = "one\n"
            mock_get.return_value.raise_for_status = lambda: None
            self.create_datasource({"name": "dup", "source_type": "url", "url": "https://example.test/a"})
            response = self.client.post(
                "/v1/external-datasources",
                json={"name": "dup", "source_type": "url", "url": "https://example.test/b"},
            )
        self.assertEqual(response.status_code, 409)


class ScriptDisabledByDefaultTests(ExternalDatasourceApiTests):
    allow_scripts = False

    def test_script_datasource_creation_is_blocked_without_opt_in(self):
        response = self.client.post("/v1/external-datasources", json={
            "name": "script-src", "source_type": "script",
            "script_interpreter": "python", "script_mode": "inline", "script_code": "print('a')\n",
        })
        self.assertEqual(response.status_code, 403)


class LdapDatasourceTests(ExternalDatasourceApiTests):
    def test_ldap_datasource_with_custom_credentials(self):
        with patch.object(api, "_fetch_ldap_datasource_values", return_value=["eng", "sales"]):
            created = self.create_datasource({
                "name": "departments", "source_type": "ldap",
                "ldap_hostname": "dc.example.test", "ldap_base_dn": "dc=example,dc=test",
                "ldap_attribute": "department",
            })
        self.assertEqual(created["cached_values"], ["eng", "sales"])
        self.assertTrue(created["config"]["bind_password_set"] is False)

    def test_ldap_datasource_reusing_existing_source(self):
        with self.engine.begin() as conn:
            source_id = conn.execute(api.ldap_sources.insert().values(
                name="corp-ad", hostname="dc.example.test", base_dn="dc=example,dc=test",
            )).inserted_primary_key[0]
        with patch.object(api, "_fetch_ldap_datasource_values", return_value=["a", "b"]) as fetch_mock:
            created = self.create_datasource({
                "name": "departments", "source_type": "ldap",
                "ldap_source_id": source_id, "ldap_attribute": "department",
            })
        self.assertEqual(created["cached_values"], ["a", "b"])
        self.assertEqual(fetch_mock.call_args.args[1], "department")

    def test_discover_ldap_attributes_endpoint(self):
        with patch.object(api, "_discover_ldap_attribute_names", return_value=["mail", "sn", "sAMAccountName"]):
            response = self.client.post("/v1/external-datasources/ldap-attributes", json={
                "ldap_hostname": "dc.example.test", "ldap_base_dn": "dc=example,dc=test",
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), ["mail", "sn", "sAMAccountName"])


class DatatypeExternalDatasourceValidationTests(ExternalDatasourceApiTests):
    def setUp(self):
        super().setUp()
        with patch.object(api.requests, "get") as mock_get:
            mock_get.return_value.text = "dc1\ndc2\n"
            mock_get.return_value.raise_for_status = lambda: None
            self.datasource = self.create_datasource({
                "name": "datacenters", "source_type": "url", "url": "https://example.test/dcs.txt",
            })
        datatype = self.client.post("/v1/datatypes", json={
            "name": "datacenter", "external_datasource_id": self.datasource["id"],
        }).json()
        self.client.post("/v1/attributes", json={"name": "dc", "data_type": datatype["name"]})
        self.client.post("/v1/assets", json={"assetname": "host1"})

    def test_value_in_datasource_list_is_accepted(self):
        response = self.client.post("/v1/assets/host1/attributes", json={"dc": "DC1"})
        self.assertEqual(response.status_code, 200, response.text)

    def test_value_not_in_datasource_list_is_rejected(self):
        response = self.client.post("/v1/assets/host1/attributes", json={"dc": "dc3"})
        self.assertEqual(response.status_code, 400)

    def test_cannot_combine_allowed_values_and_external_datasource(self):
        response = self.client.post("/v1/datatypes", json={
            "name": "conflict", "allowed_values": ["a"], "external_datasource_id": self.datasource["id"],
        })
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
