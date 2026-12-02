#!/usr/bin/env python3
"""Authenticated FastAPI service for TuxCMDB."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime
import fnmatch
import getpass
import hashlib
import logging
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    exists,
    func,
    not_,
    or_,
    select,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy import inspect

if __package__ is None or __package__ == "":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tuxcmdb.db import create_db_engine
from tuxcmdb.hypervisors import HypervisorProbeError, probe_hypervisor_connection
from filtering import And as FilterAnd
from filtering import FilterSyntaxError, Not as FilterNot, Or as FilterOr, Predicate, parse_filter
from werkzeug.security import check_password_hash, generate_password_hash
from cryptography.fernet import Fernet, InvalidToken
import requests
import uvicorn
import yaml


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_API_CONFIG = BASE_DIR / "conf" / "api.yaml"
logger = logging.getLogger(__name__)

# Candidate paths for the tuxcmdb core database config (written by 'tuxcmdb setup').
# The first existing file that contains a valid URL wins.
TUXCMDB_DB_CONFIG_CANDIDATES = (
    BASE_DIR.parent / "conf" / "database.yaml",  # development (repo root)
    Path("/opt/tuxcmdb/conf/database.yaml"),      # production installation
)

APPROVAL_NOT_PENDING = 0
APPROVAL_PENDING = 1
APPROVAL_APPROVED = 2
APPROVAL_REJECTED = 3
DEFAULT_FETCHMETHOD_OS = "default"

metadata = MetaData()
hypervisor_clusters = Table(
    "hypervisor_clusters",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(255), nullable=False, unique=True),
    Column("cluster_type", String(64), nullable=False),
    Column("management_hostname", String(255), nullable=False),
    Column("username", String(255), nullable=False),
    Column("password", Text, nullable=False),
    Column("attribute_id", Integer, ForeignKey("attributes.id", ondelete="SET NULL"), nullable=True),
    Column("verify_ssl", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

hypervisor_filters = Table(
    "hypervisor_filters",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("cluster_id", Integer, ForeignKey("hypervisor_clusters.id", ondelete="CASCADE"), nullable=False),
    Column("filter_type", String(16), nullable=False),
    Column("key", String(255), nullable=False),
    Column("values_json", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

apiusers = Table(
    "apiusers",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("username", String(120), nullable=False, unique=True),
    Column("name", String(120), nullable=True),
    Column("description", Text, nullable=True),
    Column("password_hash", String(255), nullable=False),
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("readonly", Boolean, nullable=False, server_default=text("false")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

assets = Table(
    "assets",
    metadata,
    Column("id", Integer, primary_key=True),
    # Actual uniqueness is the composite uq_assets_assetname_is_agent index below,
    # not a plain unique here: one manual and one agent asset may share a name.
    Column("assetname", String(255), nullable=False),
    Column("operatingsystem_id", Integer, ForeignKey("operatingsystems.id", ondelete="SET NULL"), nullable=True),
    Column("approved", Integer, nullable=False, server_default=text("0")),
    Column("systempass_hash", String(255), nullable=True),
    # Lets one manual and one agent-registered asset share an assetname; see
    # the uq_assets_assetname_is_agent index and register_agent().
    Column("is_agent", Boolean, nullable=False, server_default=text("false")),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("last_checkin_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

attributes = Table(
    "attributes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(120), nullable=False, unique=True),
    Column("description", Text, nullable=True),
    Column("data_type", String(32), ForeignKey("datatypes.name"), nullable=False),
    Column("allow_multiple", Boolean, nullable=False, server_default=text("false")),
    Column("immutable", Boolean, nullable=False, server_default=text("false")),
    Column("inventory_group", Boolean, nullable=False, server_default=text("false")),
    Column("is_default", Boolean, nullable=False, server_default=text("false")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

operatingsystems = Table(
    "operatingsystems",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(120), nullable=False, unique=True),
    Column("description", Text, nullable=True),
    Column("aliases", Text, nullable=False, server_default=text("'[]'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

attribute_fetchmethods = Table(
    "attribute_fetchmethods",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("attribute_id", Integer, ForeignKey("attributes.id", ondelete="CASCADE"), nullable=False),
    Column("command", Text, nullable=False),
    Column("is_default", Boolean, nullable=False, server_default=text("false")),
    Column("needs_privilege", Boolean, nullable=False, server_default=text("false")),
)

attribute_fetchmethod_operatingsystems = Table(
    "attribute_fetchmethod_operatingsystems",
    metadata,
    Column("fetchmethod_id", Integer, ForeignKey("attribute_fetchmethods.id", ondelete="CASCADE"), primary_key=True),
    Column("operatingsystem_id", Integer, ForeignKey("operatingsystems.id", ondelete="CASCADE"), primary_key=True),
)

datatypes = Table(
    "datatypes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(32), nullable=False, unique=True),
    Column("description", Text, nullable=True),
    Column("regex_pattern", Text, nullable=True),
    Column("builtin_validator", String(32), nullable=True),
    Column("allowed_values", Text, nullable=True),
    Column("external_datasource_id", Integer, ForeignKey("external_datasources.id", ondelete="SET NULL"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

assignments = Table(
    "assignments",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("asset_id", Integer, nullable=False),
    Column("attribute_id", Integer, nullable=False),
    Column("value", Text, nullable=True),
    Column("assigned", Boolean, nullable=False, server_default=text("true")),
    Column("assigned_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

agent_attribute_errors = Table(
    "agent_attribute_errors",
    metadata,
    Column("asset_id", Integer, primary_key=True),
    Column("attribute_id", Integer, primary_key=True),
    Column("reason", Text, nullable=False),
    Column("reported_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("actor_username", String(120), nullable=False),
    Column("entity_type", String(64), nullable=False),
    Column("entity_ref", String(255), nullable=False),
    Column("action", String(64), nullable=False),
    Column("details", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

ldap_sources = Table(
    "ldap_sources",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(255), nullable=False, unique=True),
    Column("hostname", String(255), nullable=False),
    Column("port", Integer, nullable=False, server_default=text("389")),
    Column("protocol", String(5), nullable=False, server_default=text("'ldap'")),
    Column("verify_certs", Boolean, nullable=False, server_default=text("true")),
    Column("server_type", String(10), nullable=False, server_default=text("'ad'")),
    Column("bind_dn", String(512), nullable=True),
    Column("bind_password", Text, nullable=True),
    Column("base_dn", String(512), nullable=False),
    Column("group_base_dn", String(512), nullable=True),
    Column("group_membership", String(10), nullable=False, server_default=text("'ad'")),
    Column("ldap_filter", String(512), nullable=False, server_default=text("'(objectClass=person)'")),
    Column("attr_username", String(64), nullable=False, server_default=text("'sAMAccountName'")),
    Column("attr_first_name", String(64), nullable=False, server_default=text("'givenName'")),
    Column("attr_last_name", String(64), nullable=False, server_default=text("'sn'")),
    Column("attr_email", String(64), nullable=False, server_default=text("'mail'")),
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

ldap_user_access = Table(
    "ldap_user_access",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("username", String(120), nullable=False, unique=True),
    Column("source_id", Integer, ForeignKey("ldap_sources.id", ondelete="SET NULL"), nullable=True),
    Column("readonly", Boolean, nullable=False, server_default=text("true")),
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("last_login_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

ldap_group_role_mappings = Table(
    "ldap_group_role_mappings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", Integer, ForeignKey("ldap_sources.id", ondelete="CASCADE"), nullable=False),
    Column("group_name", String(512), nullable=False),
    Column("readonly", Boolean, nullable=False, server_default=text("true")),
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

external_datasources = Table(
    "external_datasources",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(255), nullable=False, unique=True),
    Column("source_type", String(16), nullable=False),
    # Type-specific fields (url/file/script/ldap, incl. any encrypted ldap bind password) as one JSON blob.
    Column("config_json", Text, nullable=False),
    Column("cache_ttl_seconds", Integer, nullable=False, server_default=text("300")),
    Column("cached_values_json", Text, nullable=True),
    Column("cached_at", DateTime(timezone=True), nullable=True),
    Column("last_error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
)

security = HTTPBasic()


class HealthResponse(BaseModel):
    status: str


class OkResponse(BaseModel):
    status: str
    user: str
    readonly: bool


class MessageResponse(BaseModel):
    status: str
    message: str


class AuthenticatedUser(BaseModel):
    username: str
    readonly: bool


class APIUserOut(BaseModel):
    id: int
    username: str
    name: str | None
    description: str | None
    is_active: bool
    readonly: bool
    created_at: datetime
    changed_at: datetime


class APIUserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    name: str | None = Field(default=None, max_length=120)
    description: str | None = None
    password: str = Field(min_length=1, max_length=255)
    is_active: bool = True
    readonly: bool = False


class APIUserUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=1, max_length=120)
    name: str | None = Field(default=None, max_length=120)
    description: str | None = None
    password: str | None = Field(default=None, min_length=1, max_length=255)
    is_active: bool | None = None
    readonly: bool | None = None


class LDAPSourceOut(BaseModel):
    id: int
    name: str
    hostname: str
    port: int
    protocol: str
    verify_certs: bool
    server_type: str
    bind_dn: str | None
    bind_password_set: bool
    base_dn: str
    group_base_dn: str | None
    group_membership: str
    ldap_filter: str
    attr_username: str
    attr_first_name: str
    attr_last_name: str
    attr_email: str
    is_active: bool
    created_at: datetime
    changed_at: datetime


class LDAPSourceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    hostname: str = Field(min_length=1, max_length=255)
    port: int = 389
    protocol: str = Field(default="ldap", min_length=4, max_length=5)
    verify_certs: bool = True
    server_type: str = Field(default="ad", min_length=2, max_length=10)
    bind_dn: str | None = Field(default=None, max_length=512)
    bind_password: str | None = None
    base_dn: str = Field(min_length=1, max_length=512)
    group_base_dn: str | None = Field(default=None, max_length=512)
    group_membership: str = Field(default="ad", min_length=2, max_length=10)
    ldap_filter: str = Field(default="(objectClass=person)", min_length=1, max_length=512)
    attr_username: str = Field(default="sAMAccountName", min_length=1, max_length=64)
    attr_first_name: str = Field(default="givenName", min_length=1, max_length=64)
    attr_last_name: str = Field(default="sn", min_length=1, max_length=64)
    attr_email: str = Field(default="mail", min_length=1, max_length=64)
    is_active: bool = True


class LDAPSourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    hostname: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = None
    protocol: str | None = Field(default=None, min_length=4, max_length=5)
    verify_certs: bool | None = None
    server_type: str | None = Field(default=None, min_length=2, max_length=10)
    bind_dn: str | None = Field(default=None, max_length=512)
    bind_password: str | None = None
    base_dn: str | None = Field(default=None, min_length=1, max_length=512)
    group_base_dn: str | None = Field(default=None, max_length=512)
    group_membership: str | None = Field(default=None, min_length=2, max_length=10)
    ldap_filter: str | None = Field(default=None, min_length=1, max_length=512)
    attr_username: str | None = Field(default=None, min_length=1, max_length=64)
    attr_first_name: str | None = Field(default=None, min_length=1, max_length=64)
    attr_last_name: str | None = Field(default=None, min_length=1, max_length=64)
    attr_email: str | None = Field(default=None, min_length=1, max_length=64)
    is_active: bool | None = None


class LDAPTestStepOut(BaseModel):
    name: str
    ok: bool
    message: str
    details: list[str] = Field(default_factory=list)


class LDAPConnectionTestOut(BaseModel):
    ok: bool
    source_id: int
    source_name: str
    summary: str
    steps: list[LDAPTestStepOut] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class LDAPUserTestIn(BaseModel):
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=255)


class LDAPUserTestOut(BaseModel):
    ok: bool
    source_id: int
    source_name: str
    summary: str
    username: str
    matched_username: str | None = None
    readonly: bool | None = None
    steps: list[LDAPTestStepOut] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class LDAPUserAccessOut(BaseModel):
    id: int
    username: str
    source_id: int | None
    source_name: str | None
    readonly: bool
    is_active: bool
    last_login_at: datetime | None
    created_at: datetime
    changed_at: datetime


class LDAPUserAccessUpdate(BaseModel):
    readonly: bool | None = None
    is_active: bool | None = None


class LDAPGroupRoleMappingOut(BaseModel):
    id: int
    source_id: int
    source_name: str | None
    group_name: str
    readonly: bool
    is_active: bool
    created_at: datetime
    changed_at: datetime


class LDAPGroupRoleMappingCreate(BaseModel):
    source_id: int
    group_name: str = Field(min_length=1, max_length=512)
    readonly: bool = True
    is_active: bool = True


class LDAPGroupRoleMappingUpdate(BaseModel):
    source_id: int | None = None
    group_name: str | None = Field(default=None, min_length=1, max_length=512)
    readonly: bool | None = None
    is_active: bool | None = None


class AttributeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    data_type: str = Field(default="string", min_length=1, max_length=32)
    description: str | None = None
    allow_multiple: bool = False
    immutable: bool = False
    inventory_group: bool = False
    fetchmethods: list["AttributeFetchMethodIn"] = Field(default_factory=list)


class AttributeUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    data_type: str | None = Field(default=None, min_length=1, max_length=32)
    description: str | None = None
    allow_multiple: bool | None = None
    immutable: bool | None = None
    inventory_group: bool | None = None
    fetchmethods: list["AttributeFetchMethodIn"] | None = None


class AttributeFetchMethodIn(BaseModel):
    command: str = Field(min_length=1)
    supported_operatingsystems: list[str] = Field(default_factory=list)
    needs_privilege: bool = False

    @model_validator(mode="after")
    def validate_supported_operatingsystems(self) -> "AttributeFetchMethodIn":
        if not self.supported_operatingsystems:
            raise ValueError("Each fetch method must include one or more supported operating systems")
        return self


class AttributeFetchMethodOut(BaseModel):
    command: str
    supported_operatingsystems: list[str] = Field(default_factory=list)
    needs_privilege: bool = False


class AttributeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    data_type: str
    allow_multiple: bool
    immutable: bool
    inventory_group: bool
    description: str | None
    fetchmethods: list[AttributeFetchMethodOut] = Field(default_factory=list)
    created_at: datetime
    changed_at: datetime


class OperatingSystemOut(BaseModel):
    id: int
    name: str
    description: str | None
    aliases: list[str] = Field(default_factory=list)
    created_at: datetime
    changed_at: datetime


class OperatingSystemCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = None
    aliases: list[str] = Field(default_factory=list)


class OperatingSystemUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    aliases: list[str] | None = None


class DatatypeOut(BaseModel):
    id: int
    name: str
    description: str | None
    regex_pattern: str | None
    builtin_validator: str | None
    allowed_values: list[str] | None
    external_datasource_id: int | None
    created_at: datetime
    changed_at: datetime


class DatatypeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    description: str | None = None
    regex_pattern: str | None = None
    builtin_validator: str | None = Field(default=None, max_length=32)
    allowed_values: list[str] | None = None
    external_datasource_id: int | None = None


class DatatypeUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=32)
    description: str | None = None
    regex_pattern: str | None = None
    builtin_validator: str | None = Field(default=None, max_length=32)
    allowed_values: list[str] | None = None
    external_datasource_id: int | None = None


EXTERNAL_DATASOURCE_TYPES = ("url", "file", "script", "ldap")


class ExternalDatasourceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    source_type: Literal["url", "file", "script", "ldap"]
    cache_ttl_seconds: int = Field(default=300, ge=0)

    url: str | None = Field(default=None, max_length=2048)
    verify_ssl: bool = True

    file_path: str | None = Field(default=None, max_length=4096)

    script_interpreter: Literal["python", "bash"] | None = None
    script_mode: Literal["inline", "file"] | None = None
    script_code: str | None = None
    script_path: str | None = Field(default=None, max_length=4096)

    ldap_source_id: int | None = None
    ldap_hostname: str | None = Field(default=None, max_length=255)
    ldap_port: int = 389
    ldap_protocol: str = Field(default="ldap", min_length=4, max_length=5)
    ldap_verify_certs: bool = True
    ldap_bind_dn: str | None = Field(default=None, max_length=512)
    ldap_bind_password: str | None = None
    ldap_base_dn: str | None = Field(default=None, max_length=512)
    ldap_filter: str = Field(default="(objectClass=person)", min_length=1, max_length=512)
    ldap_attribute: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_source_fields(self) -> "ExternalDatasourceCreate":
        if self.source_type == "url":
            if not self.url or not self.url.strip():
                raise ValueError("url is required for source_type 'url'")
        elif self.source_type == "file":
            if not self.file_path or not self.file_path.strip():
                raise ValueError("file_path is required for source_type 'file'")
        elif self.source_type == "script":
            if self.script_interpreter not in ("python", "bash"):
                raise ValueError("script_interpreter must be 'python' or 'bash'")
            if self.script_mode == "inline":
                if not self.script_code or not self.script_code.strip():
                    raise ValueError("script_code is required when script_mode is 'inline'")
            elif self.script_mode == "file":
                if not self.script_path or not self.script_path.strip():
                    raise ValueError("script_path is required when script_mode is 'file'")
            else:
                raise ValueError("script_mode must be 'inline' or 'file'")
        elif self.source_type == "ldap":
            if not self.ldap_attribute or not self.ldap_attribute.strip():
                raise ValueError("ldap_attribute is required for source_type 'ldap'")
            if self.ldap_source_id is None and (not self.ldap_hostname or not self.ldap_base_dn):
                raise ValueError("ldap_hostname and ldap_base_dn are required unless ldap_source_id is set")
        return self


class ExternalDatasourceUpdate(ExternalDatasourceCreate):
    pass


class ExternalDatasourceOut(BaseModel):
    id: int
    name: str
    source_type: str
    cache_ttl_seconds: int
    config: dict[str, Any]
    cached_values: list[str] | None
    cached_at: datetime | None
    last_error: str | None
    created_at: datetime
    changed_at: datetime


class ExternalDatasourceLdapAttributesRequest(BaseModel):
    ldap_source_id: int | None = None
    ldap_hostname: str | None = Field(default=None, max_length=255)
    ldap_port: int = 389
    ldap_protocol: str = Field(default="ldap", min_length=4, max_length=5)
    ldap_verify_certs: bool = True
    ldap_bind_dn: str | None = Field(default=None, max_length=512)
    ldap_bind_password: str | None = None
    ldap_base_dn: str | None = Field(default=None, max_length=512)
    ldap_filter: str = Field(default="(objectClass=person)", min_length=1, max_length=512)

    @model_validator(mode="after")
    def validate_connection_fields(self) -> "ExternalDatasourceLdapAttributesRequest":
        if self.ldap_source_id is None and (not self.ldap_hostname or not self.ldap_base_dn):
            raise ValueError("ldap_hostname and ldap_base_dn are required unless ldap_source_id is set")
        return self


class HypervisorClusterCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    cluster_type: str = Field(min_length=1, max_length=64)
    management_hostname: str = Field(min_length=1, max_length=255)
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1)
    attribute_id: int | None = None
    verify_ssl: bool = True


class HypervisorClusterUpdate(HypervisorClusterCreate):
    password: str | None = None


class HypervisorFilterCreate(BaseModel):
    filter_type: Literal["include", "exclude"]
    key: str = Field(min_length=1, max_length=255)
    values: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_values(self) -> "HypervisorFilterCreate":
        cleaned = normalize_enum_values(self.values)
        if not cleaned:
            raise ValueError("At least one value is required")
        self.values = cleaned
        return self


class HypervisorFilterOut(BaseModel):
    id: int
    cluster_id: int
    filter_type: str
    key: str
    values: list[str]
    created_at: datetime
    changed_at: datetime


class AssetCreate(BaseModel):
    assetname: str = Field(min_length=1, max_length=255)


class AssetUpdate(BaseModel):
    assetname: str | None = Field(default=None, min_length=1, max_length=255)


class AssetAssignRequest(BaseModel):
    attribute_id: int | None = None
    attribute_name: str | None = Field(default=None, min_length=1, max_length=120)
    value: str | None = None

    @model_validator(mode="after")
    def validate_selector(self) -> "AssetAssignRequest":
        has_id = self.attribute_id is not None
        has_name = self.attribute_name is not None
        if has_id == has_name:
            raise ValueError("Provide exactly one of attribute_id or attribute_name")

        if self.attribute_name is not None:
            normalized = self.attribute_name.strip().lower()
            if not normalized:
                raise ValueError("attribute_name must not be empty")
            self.attribute_name = normalized

        return self


def parse_asset_assign_payload(payload: dict[str, Any]) -> tuple[int | None, str | None, str | None]:
    reserved = {"attribute_id", "attribute_name", "value"}
    keys = set(payload.keys())

    if keys & reserved:
        extra_keys = keys - reserved
        if extra_keys:
            raise HTTPException(
                status_code=400,
                detail="When using attribute_id/attribute_name format, only attribute_id, attribute_name, and value are allowed",
            )

        try:
            request = AssetAssignRequest(**payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return request.attribute_id, request.attribute_name, request.value

    if len(payload) != 1:
        raise HTTPException(
            status_code=400,
            detail="Provide either {attribute_name, value} style payload or a single-key shorthand payload",
        )

    attribute_name, raw_value = next(iter(payload.items()))
    normalized_name = attribute_name.strip().lower()
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Attribute name must not be empty")

    if raw_value is None:
        value: str | None = None
    elif isinstance(raw_value, str):
        value = raw_value
    else:
        value = str(raw_value)

    return None, normalized_name, value


def resolve_asset_ref(conn: Connection, asset_ref: str) -> Any:
    asset_ref = asset_ref.strip()

    if asset_ref.isdigit():
        row = conn.execute(
            select(assets.c.id, assets.c.active).where(assets.c.id == int(asset_ref))
        ).one_or_none()
        if row is not None:
            return row

    normalized_assetname = normalize_assetname(asset_ref)
    rows = conn.execute(
        select(assets.c.id, assets.c.active).where(assets.c.assetname == normalized_assetname)
    ).all()
    if not rows:
        raise HTTPException(status_code=404, detail="Asset not found")
    if len(rows) > 1:
        # A manual and an agent asset can share a name until merged/approved; fall
        # back to the sole active one, otherwise the reference is truly ambiguous.
        active_rows = [row for row in rows if row.active]
        if len(active_rows) == 1:
            return active_rows[0]
        raise HTTPException(
            status_code=409,
            detail=f"Assetname '{normalized_assetname}' is ambiguous; use the numeric asset ID instead",
        )
    return rows[0]


def resolve_attribute_ref(conn: Connection, attribute_ref: str) -> Any:
    attribute_ref = attribute_ref.strip()

    row = None
    if attribute_ref.isdigit():
        row = conn.execute(
            select(attributes.c.id, attributes.c.name, attributes.c.allow_multiple).where(attributes.c.id == int(attribute_ref))
        ).one_or_none()
        if row is not None:
            return row

    normalized_name = attribute_ref.lower()
    row = conn.execute(
        select(attributes.c.id, attributes.c.name, attributes.c.allow_multiple).where(attributes.c.name == normalized_name)
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Attribute not found")
    return row


class AssignedAttributeOut(BaseModel):
    attribute_id: int
    name: str
    value: str | None
    assigned_at: datetime
    history_count: int = 1


class AssignmentHistoryOut(BaseModel):
    id: int
    attribute_id: int
    attribute_name: str
    value: str | None
    assigned: bool
    assigned_at: datetime
    changed_at: datetime


class AuditLogOut(BaseModel):
    id: int
    actor_username: str
    entity_type: str
    entity_ref: str
    action: str
    details: str | None
    created_at: datetime


class AgentAttributeErrorOut(BaseModel):
    attribute_id: int
    attribute_name: str
    reason: str
    reported_at: datetime


class AssetOut(BaseModel):
    id: int
    assetname: str
    approved: int
    active: bool
    last_checkin_at: datetime | None
    created_at: datetime
    changed_at: datetime
    attributes: list[AssignedAttributeOut] = Field(default_factory=list)
    invalid_attributes: list[AgentAttributeErrorOut] = Field(default_factory=list)


class AssetMergeCandidateOut(BaseModel):
    id: int
    assetname: str


class AssetApproveRequest(BaseModel):
    mode: Literal["approve_new", "map_existing"] = "approve_new"
    source_asset_id: int | None = None

    @model_validator(mode="after")
    def validate_source(self) -> "AssetApproveRequest":
        if self.mode == "map_existing" and self.source_asset_id is None:
            raise ValueError("source_asset_id is required when mode is map_existing")
        if self.mode == "approve_new" and self.source_asset_id is not None:
            raise ValueError("source_asset_id is only valid when mode is map_existing")
        return self


class BulkApprovalItem(BaseModel):
    pending_asset_id: int
    action: Literal["approve_new", "map_existing", "leave_pending"]
    source_asset_id: int | None = None

    @model_validator(mode="after")
    def validate_source(self) -> "BulkApprovalItem":
        if self.action == "map_existing" and self.source_asset_id is None:
            raise ValueError("source_asset_id is required when action is map_existing")
        if self.action != "map_existing" and self.source_asset_id is not None:
            raise ValueError("source_asset_id is only valid when action is map_existing")
        return self


class BulkApprovalRequest(BaseModel):
    items: list[BulkApprovalItem]


class AssetMergeRequest(BaseModel):
    target_asset_id: int


class AgentRegisterRequest(BaseModel):
    asset_id: int | None = None
    assetname: str | None = Field(default=None, min_length=1, max_length=255)


class AgentRegisterResponse(BaseModel):
    id: int
    assetname: str
    approved: int
    systempass: str


class AgentAuthRequest(BaseModel):
    asset_id: int
    systempass: str = Field(min_length=1, max_length=255)
    operating_system: str | None = Field(default=None, min_length=1, max_length=120)


class AgentAttributeTaskOut(BaseModel):
    attribute_id: int
    attribute_name: str
    data_type: str
    allow_multiple: bool
    commands: list["AgentCommandOut"]


class AgentCommandOut(BaseModel):
    command: str
    needs_privilege: bool = False


class AgentBootstrapResponse(BaseModel):
    approved: int
    asset_id: int
    assetname: str
    tasks: list[AgentAttributeTaskOut] = Field(default_factory=list)


class AgentAttributeValueIn(BaseModel):
    attribute_name: str = Field(min_length=1, max_length=120)
    value: str | None = None


class AgentReportRequest(BaseModel):
    asset_id: int
    systempass: str = Field(min_length=1, max_length=255)
    values: list[AgentAttributeValueIn] = Field(default_factory=list)


class AgentReportError(BaseModel):
    index: int
    attribute_name: str
    reason: str


class AgentReportResponse(MessageResponse):
    updated_count: int
    unchanged_count: int
    rejected_count: int
    errors: list[AgentReportError] = Field(default_factory=list)


def _load_tuxcmdb_database_url(path: Path) -> str | None:
    """Read database.url from a tuxcmdb database.yaml config file."""
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    db_cfg = data.get("database")
    if not isinstance(db_cfg, dict):
        return None
    url = db_cfg.get("url")
    return str(url) if isinstance(url, str) and url else None


def load_api_config(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("Invalid API config format")
    api_cfg = data.get("api")
    if not isinstance(api_cfg, dict):
        return {}
    return api_cfg


def resolve_database_url(config_path: Path = DEFAULT_API_CONFIG) -> str:
    api_cfg = load_api_config(config_path)
    database_url: str | None = api_cfg.get("database_url") or None

    if not database_url:
        database_url = os.getenv("DATABASE_URL") or None

    if not database_url:
        for candidate in TUXCMDB_DB_CONFIG_CANDIDATES:
            database_url = _load_tuxcmdb_database_url(candidate)
            if database_url:
                break

    if not database_url:
        raise ValueError(
            "No database URL configured. Set 'api.database_url' in api.yaml, "
            "set the DATABASE_URL environment variable, or run 'tuxcmdb setup' "
            "to create /opt/tuxcmdb/conf/database.yaml."
        )

    return database_url


def create_apiuser_cli(
    *,
    config_path: Path,
    username: str,
    password: str,
    name: str | None,
    description: str | None,
    is_active: bool,
    readonly: bool,
) -> None:
    normalized_username = username.strip()
    if not normalized_username:
        raise ValueError("username must not be empty")
    if not password:
        raise ValueError("password must not be empty")

    engine = create_db_engine(resolve_database_url(config_path))
    metadata.create_all(engine, tables=[apiusers, audit_log])

    with engine.begin() as conn:
        existing = conn.execute(
            select(apiusers.c.id).where(apiusers.c.username == normalized_username)
        ).scalar_one_or_none()
        if existing is not None:
            raise ValueError(f"API user '{normalized_username}' already exists")

        conn.execute(
            apiusers.insert().values(
                username=normalized_username,
                name=name or None,
                description=description or None,
                password_hash=generate_password_hash(password),
                is_active=is_active,
                readonly=readonly,
            )
        )
        log_audit_entry(
            conn,
            "local-cli",
            "apiuser",
            normalized_username,
            "create",
            {
                "name": name or None,
                "description": description or None,
                "is_active": is_active,
                "readonly": readonly,
            },
        )


def run_create_user_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="tuxcmdb-api create-user",
        description="Create an API user directly in the configured database.",
    )
    parser.add_argument("--username", required=True, help="API username")
    parser.add_argument("--password", help="API password. If omitted, prompt securely")
    parser.add_argument("--name", help="Display name", default=None)
    parser.add_argument("--description", help="Description", default=None)
    parser.add_argument("--readonly", action="store_true", help="Create user with readonly access")
    parser.add_argument("--inactive", action="store_true", help="Create user as inactive")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_API_CONFIG),
        help=f"Path to api.yaml (default: {DEFAULT_API_CONFIG})",
    )
    args = parser.parse_args(argv)

    password = args.password
    if password is None:
        first = getpass.getpass("New password: ")
        second = getpass.getpass("Repeat password: ")
        if first != second:
            print("Error: passwords do not match", file=sys.stderr)
            return 2
        password = first

    try:
        create_apiuser_cli(
            config_path=Path(args.config),
            username=args.username,
            password=password,
            name=args.name,
            description=args.description,
            is_active=not args.inactive,
            readonly=args.readonly,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(f"Created API user '{args.username.strip()}'")
    return 0


def print_top_level_help() -> None:
    prog = Path(sys.argv[0]).name or "tuxcmdb-api"
    print(
        "\n".join(
            [
                f"usage: {prog} [--help] [create-user [options]]",
                "",
                "Commands:",
                "  create-user    Create an API user in the configured database",
                "",
                "Without a command, the API server starts normally.",
                f"Use '{prog} create-user --help' for create-user options.",
            ]
        )
    )


def normalize_assetname(value: str) -> str:
    return value.strip().lower()


def normalize_apiuser_username(value: str) -> str:
    username = value.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username must not be empty")
    return username


def _to_ldap_source_out(row: Any) -> LDAPSourceOut:
    return LDAPSourceOut(
        id=row.id,
        name=row.name,
        hostname=row.hostname,
        port=row.port,
        protocol=row.protocol,
        verify_certs=row.verify_certs,
        server_type=row.server_type,
        bind_dn=row.bind_dn,
        bind_password_set=bool(row.bind_password),
        base_dn=row.base_dn,
        group_base_dn=row.group_base_dn,
        group_membership=row.group_membership,
        ldap_filter=row.ldap_filter,
        attr_username=row.attr_username,
        attr_first_name=row.attr_first_name,
        attr_last_name=row.attr_last_name,
        attr_email=row.attr_email,
        is_active=row.is_active,
        created_at=row.created_at,
        changed_at=row.changed_at,
    )


def _ldap_result_detail(connection: Any) -> str:
    result = getattr(connection, "result", None)
    if not isinstance(result, dict):
        return ""

    description = str(result.get("description") or "").strip()
    message = str(result.get("message") or "").strip()
    if description and message:
        return f"{description} - {message}"
    return description or message


def _load_ldap_source_row(conn: Connection, source_id: int) -> Any | None:
    return conn.execute(
        select(
            ldap_sources.c.id,
            ldap_sources.c.name,
            ldap_sources.c.hostname,
            ldap_sources.c.port,
            ldap_sources.c.protocol,
            ldap_sources.c.verify_certs,
            ldap_sources.c.server_type,
            ldap_sources.c.bind_dn,
            ldap_sources.c.bind_password,
            ldap_sources.c.base_dn,
            ldap_sources.c.group_base_dn,
            ldap_sources.c.group_membership,
            ldap_sources.c.ldap_filter,
            ldap_sources.c.attr_username,
            ldap_sources.c.attr_first_name,
            ldap_sources.c.attr_last_name,
            ldap_sources.c.attr_email,
            ldap_sources.c.is_active,
            ldap_sources.c.created_at,
            ldap_sources.c.changed_at,
        ).where(ldap_sources.c.id == source_id)
    ).one_or_none()


def _ldap_test_connection(source: Any, *, ldap_secret_key: str) -> LDAPConnectionTestOut:
    steps: list[LDAPTestStepOut] = []
    warnings: list[str] = []

    if not source.is_active:
        warnings.append("This source is disabled, so normal login will not use it.")

    try:
        import ldap3  # type: ignore
    except Exception as exc:
        summary = "ldap3 is not installed in the API environment"
        logger.warning("LDAP connection test failed for source %s: %s", source.name, summary)
        return LDAPConnectionTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            steps=[LDAPTestStepOut(name="import", ok=False, message=summary, details=[str(exc)])],
            warnings=warnings,
        )

    tls_ctx = ldap3.Tls(validate=ssl.CERT_REQUIRED if source.verify_certs else ssl.CERT_NONE)
    server = ldap3.Server(
        source.hostname,
        port=int(source.port),
        use_ssl=str(source.protocol).lower() == "ldaps",
        tls=tls_ctx,
        get_info=ldap3.NONE,
        connect_timeout=5,
    )
    steps.append(
        LDAPTestStepOut(
            name="server",
            ok=True,
            message=f"Created LDAP server target {source.hostname}:{int(source.port)}",
            details=[f"Protocol: {source.protocol}", f"Verify certs: {source.verify_certs}"],
        )
    )

    bind_dn = str(source.bind_dn or "").strip() or None
    bind_password = _decrypt_ldap_bind_password(source.bind_password, secret_value=ldap_secret_key)
    try:
        service_conn = ldap3.Connection(
            server,
            user=bind_dn,
            password=bind_password,
            authentication=ldap3.SIMPLE if bind_dn else ldap3.ANONYMOUS,
            auto_bind=ldap3.AUTO_BIND_NO_TLS,
        )
    except Exception as exc:
        summary = "Unable to bind to the LDAP server"
        logger.warning("LDAP connection test failed for source %s: %s", source.name, summary)
        return LDAPConnectionTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            steps=steps + [LDAPTestStepOut(name="bind", ok=False, message=summary, details=[str(exc)])],
            warnings=warnings,
        )

    bind_detail = _ldap_result_detail(service_conn)
    steps.append(
        LDAPTestStepOut(
            name="bind",
            ok=True,
            message="Service bind succeeded",
            details=[detail for detail in [bind_detail, f"Bind DN: {bind_dn or '(anonymous)'}"] if detail],
        )
    )

    search_attr = str(source.attr_username or "sAMAccountName")
    base_filter = str(source.ldap_filter or "(objectClass=person)")
    try:
        search_ok = service_conn.search(
            search_base=str(source.base_dn),
            search_filter=base_filter,
            search_scope=ldap3.SUBTREE,
            attributes=[search_attr],
        )
    except Exception as exc:
        service_conn.unbind()
        summary = "LDAP bind succeeded, but the directory search failed"
        logger.warning("LDAP connection test failed for source %s: %s", source.name, summary)
        return LDAPConnectionTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            steps=steps + [LDAPTestStepOut(name="search", ok=False, message=summary, details=[str(exc), f"Base DN: {source.base_dn}", f"Filter: {base_filter}"])],
            warnings=warnings,
        )

    if not search_ok or not service_conn.entries:
        detail = _ldap_result_detail(service_conn)
        service_conn.unbind()
        summary = "LDAP bind succeeded, but no entries matched the configured base DN and filter"
        logger.warning("LDAP connection test failed for source %s: %s", source.name, summary)
        search_details = [f"Base DN: {source.base_dn}", f"Filter: {base_filter}"]
        if detail:
            search_details.insert(0, detail)
        return LDAPConnectionTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            steps=steps + [LDAPTestStepOut(name="search", ok=False, message=summary, details=search_details)],
            warnings=warnings,
        )

    entry = service_conn.entries[0]
    sample_username = str(source.name)
    try:
        values = list(entry[search_attr].values)
        if values:
            sample_username = str(values[0])
    except Exception:
        pass
    service_conn.unbind()

    steps.append(
        LDAPTestStepOut(
            name="search",
            ok=True,
            message="Directory search succeeded",
            details=[
                f"Base DN: {source.base_dn}",
                f"Filter: {base_filter}",
                f"Matched DN: {entry.entry_dn}",
                f"Sample username: {sample_username}",
            ],
        )
    )

    summary = "LDAP connection test succeeded"
    logger.info("LDAP connection test succeeded for source %s", source.name)
    return LDAPConnectionTestOut(ok=True, source_id=int(source.id), source_name=str(source.name), summary=summary, steps=steps, warnings=warnings)


def _ldap_test_user(conn: Connection, source: Any, username: str, password: str, *, ldap_secret_key: str) -> LDAPUserTestOut:
    steps: list[LDAPTestStepOut] = []

    if not source.is_active:
        summary = "This source is disabled, so the login path will skip it"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            steps=[LDAPTestStepOut(name="source", ok=False, message=summary, details=["Enable the source before testing user login."])],
        )

    try:
        import ldap3  # type: ignore
    except Exception as exc:
        summary = "ldap3 is not installed in the API environment"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            steps=[LDAPTestStepOut(name="import", ok=False, message=summary, details=[str(exc)])],
        )

    tls_ctx = ldap3.Tls(validate=ssl.CERT_REQUIRED if source.verify_certs else ssl.CERT_NONE)
    server = ldap3.Server(
        source.hostname,
        port=int(source.port),
        use_ssl=str(source.protocol).lower() == "ldaps",
        tls=tls_ctx,
        get_info=ldap3.NONE,
        connect_timeout=5,
    )

    bind_dn = str(source.bind_dn or "").strip() or None
    bind_password = _decrypt_ldap_bind_password(source.bind_password, secret_value=ldap_secret_key)
    try:
        service_conn = ldap3.Connection(
            server,
            user=bind_dn,
            password=bind_password,
            authentication=ldap3.SIMPLE if bind_dn else ldap3.ANONYMOUS,
            auto_bind=ldap3.AUTO_BIND_NO_TLS,
        )
    except Exception as exc:
        summary = "Unable to bind to the LDAP server"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            steps=[LDAPTestStepOut(name="bind", ok=False, message=summary, details=[str(exc)])],
        )

    steps.append(LDAPTestStepOut(name="bind", ok=True, message="Service bind succeeded", details=[f"Bind DN: {bind_dn or '(anonymous)'}"]))

    search_attr = str(source.attr_username or "sAMAccountName")
    base_filter = str(source.ldap_filter or "(objectClass=person)")
    escaped_username = _ldap_escape_filter(username)
    search_filter = f"(&{base_filter}({search_attr}={escaped_username}))"

    try:
        search_ok = service_conn.search(
            search_base=str(source.base_dn),
            search_filter=search_filter,
            search_scope=ldap3.SUBTREE,
            attributes=[search_attr],
        )
    except Exception as exc:
        service_conn.unbind()
        summary = "LDAP bind succeeded, but the user lookup failed"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            steps=steps + [LDAPTestStepOut(name="search", ok=False, message=summary, details=[str(exc), f"Base DN: {source.base_dn}", f"Filter: {search_filter}"])],
        )

    if not search_ok or not service_conn.entries:
        detail = _ldap_result_detail(service_conn)
        service_conn.unbind()
        summary = "User lookup failed before the password check"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        search_details = [f"Base DN: {source.base_dn}", f"Filter: {search_filter}"]
        if detail:
            search_details.insert(0, detail)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            steps=steps + [LDAPTestStepOut(name="search", ok=False, message=summary, details=search_details)],
        )

    entry = service_conn.entries[0]
    user_dn = entry.entry_dn
    matched_username = username
    try:
        values = list(entry[search_attr].values)
        if values:
            matched_username = str(values[0])
    except Exception:
        pass

    user_groups = _ldap_user_groups(service_conn, source, user_dn, ldap3)
    service_conn.unbind()

    steps.append(
        LDAPTestStepOut(
            name="search",
            ok=True,
            message="User lookup succeeded",
            details=[f"Base DN: {source.base_dn}", f"Filter: {search_filter}", f"Matched DN: {user_dn}", f"Matched username: {matched_username}"],
        )
    )

    try:
        user_conn = ldap3.Connection(
            server,
            user=user_dn,
            password=password,
            authentication=ldap3.SIMPLE,
            auto_bind=ldap3.AUTO_BIND_NO_TLS,
        )
        ok = user_conn.bind()
    except Exception as exc:
        summary = "The user password could not be validated"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            matched_username=matched_username,
            steps=steps + [LDAPTestStepOut(name="bind_user", ok=False, message=summary, details=[str(exc), f"User DN: {user_dn}"])],
        )

    bind_detail = _ldap_result_detail(user_conn)
    user_conn.unbind()

    if not ok:
        summary = "The user password could not be validated"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        bind_details = [f"User DN: {user_dn}"]
        if bind_detail:
            bind_details.insert(0, bind_detail)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            matched_username=matched_username,
            steps=steps + [LDAPTestStepOut(name="bind_user", ok=False, message=summary, details=bind_details)],
        )

    access_row = conn.execute(
        select(ldap_user_access.c.id, ldap_user_access.c.readonly, ldap_user_access.c.is_active).where(ldap_user_access.c.username == matched_username)
    ).one_or_none()

    group_rule = conn.execute(
        select(ldap_group_role_mappings.c.id, ldap_group_role_mappings.c.readonly)
        .where(
            and_(
                ldap_group_role_mappings.c.source_id == source.id,
                ldap_group_role_mappings.c.is_active.is_(True),
                ldap_group_role_mappings.c.group_name.in_(user_groups),
            )
        )
        .order_by(ldap_group_role_mappings.c.id)
    ).one_or_none() if user_groups else None

    if access_row is not None and not access_row.is_active:
        summary = "The user exists locally, but the local LDAP access policy is disabled"
        logger.warning("LDAP user test failed for source %s and username %s: %s", source.name, username, summary)
        return LDAPUserTestOut(
            ok=False,
            source_id=int(source.id),
            source_name=str(source.name),
            summary=summary,
            username=username,
            matched_username=matched_username,
            steps=steps + [LDAPTestStepOut(name="policy", ok=False, message=summary, details=[f"Access policy ID: {access_row.id}", f"Readonly: {access_row.readonly}"])],
        )

    readonly = bool(access_row.readonly) if access_row is not None else bool(group_rule.readonly) if group_rule is not None else True
    warnings = []
    if access_row is None:
        warnings.append("No local access policy exists yet; the first successful login would create one.")
        if group_rule is not None:
            warnings.append(f"Matching group policy {group_rule.id} would set readonly={bool(group_rule.readonly)} on first login.")
    elif group_rule is not None:
        warnings.append(f"Group policy {group_rule.id} also matches this user; local policy takes precedence.")

    steps.append(
        LDAPTestStepOut(
            name="policy",
            ok=True,
            message="Local access policy evaluated",
            details=[f"Readonly: {readonly}", f"Local policy: {'present' if access_row is not None else 'absent'}", f"Matched groups: {', '.join(user_groups) if user_groups else '(none)'}"],
        )
    )

    summary = "User login test succeeded"
    logger.info("LDAP user test succeeded for source %s and username %s", source.name, matched_username)
    return LDAPUserTestOut(ok=True, source_id=int(source.id), source_name=str(source.name), summary=summary, username=username, matched_username=matched_username, readonly=readonly, steps=steps, warnings=warnings)


def _ldap_escape_filter(value: str) -> str:
    return (
        value.replace("\\", "\\5c")
        .replace("*", "\\2a")
        .replace("(", "\\28")
        .replace(")", "\\29")
        .replace("\x00", "\\00")
    )


def _fernet_from_secret(secret_value: str) -> Fernet:
    digest = hashlib.sha256(secret_value.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def _encrypt_ldap_bind_password(raw_password: str | None, *, secret_value: str) -> str | None:
    if raw_password is None:
        return None
    value = raw_password.strip()
    if not value:
        return None
    token = _fernet_from_secret(secret_value).encrypt(value.encode("utf-8")).decode("utf-8")
    return f"enc:v1:{token}"


def _decrypt_ldap_bind_password(stored_value: str | None, *, secret_value: str) -> str | None:
    if stored_value is None:
        return None
    value = stored_value.strip()
    if not value:
        return None
    if not value.startswith("enc:v1:"):
        return value
    token = value[len("enc:v1:") :]
    try:
        clear = _fernet_from_secret(secret_value).decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None
    return clear


def _parse_external_datasource_value_list(text_payload: str) -> list[str]:
    stripped = text_payload.strip()
    if not stripped:
        return []
    if stripped[0] in "[{":
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item or "").strip()]
    return [line.strip() for line in stripped.splitlines() if line.strip()]


def _fetch_url_datasource_values(config: dict[str, Any]) -> list[str]:
    response = requests.get(config["url"], timeout=15, verify=config.get("verify_ssl", True))
    response.raise_for_status()
    return _parse_external_datasource_value_list(response.text)


def _fetch_file_datasource_values(config: dict[str, Any]) -> list[str]:
    path = Path(config["file_path"])
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    return _parse_external_datasource_value_list(path.read_text(encoding="utf-8", errors="replace"))


# Resolve the interpreter lazily (not at import time) so a missing bash on a given
# host only breaks bash-type datasources, not the whole app.
def _script_interpreter_argv(interpreter: str) -> list[str]:
    if interpreter == "python":
        return [sys.executable]
    if interpreter == "bash":
        return ["/bin/bash"]
    raise ValueError(f"Unsupported script interpreter '{interpreter}'")


def _run_script_datasource_values(config: dict[str, Any]) -> list[str]:
    argv = _script_interpreter_argv(str(config.get("interpreter")))
    cleanup: Path | None = None
    if config.get("mode") == "file":
        script_path = config.get("path")
        if not script_path or not Path(script_path).is_file():
            raise FileNotFoundError(f"Script file not found: {script_path}")
        run_argv = [*argv, str(script_path)]
    else:
        suffix = ".py" if config.get("interpreter") == "python" else ".sh"
        with tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False, encoding="utf-8") as handle:
            handle.write(config.get("code") or "")
            cleanup = Path(handle.name)
        run_argv = [*argv, str(cleanup)]

    try:
        result = subprocess.run(run_argv, capture_output=True, text=True, timeout=30, check=False)
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)

    if result.returncode != 0:
        detail = (result.stderr or "").strip() or (result.stdout or "").strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"Script exited with an error: {detail}")
    return _parse_external_datasource_value_list(result.stdout)


def _resolve_ldap_connection_params(
    conn: Connection,
    *,
    ldap_source_id: int | None,
    hostname: str | None,
    port: int,
    protocol: str,
    verify_certs: bool,
    bind_dn: str | None,
    bind_password: str | None,
    base_dn: str | None,
    ldap_filter: str,
    ldap_secret_key: str,
) -> dict[str, Any]:
    if ldap_source_id is not None:
        source = conn.execute(
            select(
                ldap_sources.c.hostname, ldap_sources.c.port, ldap_sources.c.protocol,
                ldap_sources.c.verify_certs, ldap_sources.c.bind_dn, ldap_sources.c.bind_password,
                ldap_sources.c.base_dn,
            ).where(ldap_sources.c.id == ldap_source_id)
        ).one_or_none()
        if source is None:
            raise HTTPException(status_code=400, detail=f"LDAP source {ldap_source_id} not found")
        return {
            "hostname": source.hostname, "port": source.port, "protocol": source.protocol,
            "verify_certs": source.verify_certs, "bind_dn": source.bind_dn,
            "bind_password": _decrypt_ldap_bind_password(source.bind_password, secret_value=ldap_secret_key),
            "base_dn": source.base_dn, "ldap_filter": ldap_filter,
        }
    if not hostname or not base_dn:
        raise HTTPException(status_code=400, detail="hostname and base_dn are required")
    return {
        "hostname": hostname, "port": port, "protocol": protocol, "verify_certs": verify_certs,
        "bind_dn": bind_dn, "bind_password": bind_password, "base_dn": base_dn, "ldap_filter": ldap_filter,
    }


def _ldap_connect(params: dict[str, Any]) -> tuple[Any, Any]:
    import ldap3  # type: ignore

    tls_ctx = ldap3.Tls(validate=ssl.CERT_REQUIRED if params["verify_certs"] else ssl.CERT_NONE)
    server = ldap3.Server(
        params["hostname"], port=int(params["port"]),
        use_ssl=str(params["protocol"]).lower() == "ldaps",
        tls=tls_ctx, get_info=ldap3.NONE, connect_timeout=5,
    )
    bind_dn = str(params.get("bind_dn") or "").strip() or None
    connection = ldap3.Connection(
        server, user=bind_dn, password=params.get("bind_password"),
        authentication=ldap3.SIMPLE if bind_dn else ldap3.ANONYMOUS,
        auto_bind=ldap3.AUTO_BIND_NO_TLS,
    )
    return ldap3, connection


def _fetch_ldap_datasource_values(params: dict[str, Any], attribute: str) -> list[str]:
    ldap3_module, connection = _ldap_connect(params)
    try:
        connection.search(
            search_base=params["base_dn"],
            search_filter=params.get("ldap_filter") or "(objectClass=person)",
            search_scope=ldap3_module.SUBTREE,
            attributes=[attribute],
        )
        values: set[str] = set()
        for entry in connection.entries:
            try:
                entry_values = entry[attribute].values
            except Exception:
                continue
            for value in entry_values:
                text_value = str(value or "").strip()
                if text_value:
                    values.add(text_value)
        return sorted(values)
    finally:
        connection.unbind()


def _discover_ldap_attribute_names(params: dict[str, Any], *, sample_size: int = 5) -> list[str]:
    ldap3_module, connection = _ldap_connect(params)
    try:
        connection.search(
            search_base=params["base_dn"],
            search_filter=params.get("ldap_filter") or "(objectClass=person)",
            search_scope=ldap3_module.SUBTREE,
            attributes=[ldap3_module.ALL_ATTRIBUTES],
            size_limit=sample_size,
        )
        names: set[str] = set()
        for entry in connection.entries[:sample_size]:
            names.update(entry.entry_attributes)
        return sorted(names)
    finally:
        connection.unbind()


def fetch_external_datasource_values(
    conn: Connection, source_type: str, config: dict[str, Any], *, allow_scripts: bool, ldap_secret_key: str,
) -> tuple[list[str] | None, str | None]:
    """Returns (values, error) - exactly one is populated."""
    try:
        if source_type == "url":
            values = _fetch_url_datasource_values(config)
        elif source_type == "file":
            values = _fetch_file_datasource_values(config)
        elif source_type == "script":
            if not allow_scripts:
                return None, "Script execution is disabled on this server (set api.allow_external_datasource_scripts: true)"
            values = _run_script_datasource_values(config)
        elif source_type == "ldap":
            params = _resolve_ldap_connection_params(
                conn,
                ldap_source_id=config.get("ldap_source_id"),
                hostname=config.get("hostname"),
                port=config.get("port", 389),
                protocol=config.get("protocol", "ldap"),
                verify_certs=config.get("verify_certs", True),
                bind_dn=config.get("bind_dn"),
                bind_password=_decrypt_ldap_bind_password(config.get("bind_password"), secret_value=ldap_secret_key)
                if config.get("ldap_source_id") is None else None,
                base_dn=config.get("base_dn"),
                ldap_filter=config.get("ldap_filter") or "(objectClass=person)",
                ldap_secret_key=ldap_secret_key,
            )
            values = _fetch_ldap_datasource_values(params, config["attribute"])
        else:
            return None, f"Unsupported source_type '{source_type}'"
    except HTTPException:
        raise
    except Exception as exc:
        return None, str(exc)
    return normalize_enum_values(values), None


def _ldap_user_groups(service_conn: Any, source: Any, user_dn: str, ldap3_module: Any) -> list[str]:
    groups: set[str] = set()

    try:
        membership_mode = str(source.group_membership or "").lower()
    except Exception:
        membership_mode = ""

    try:
        if service_conn.entries:
            entry = service_conn.entries[0]
            member_of_values = getattr(entry, "memberOf", None)
            if member_of_values is not None:
                for item in list(member_of_values.values):
                    name = str(item or "").strip()
                    if name:
                        groups.add(name.lower())
    except Exception:
        pass

    group_base = str(source.group_base_dn or source.base_dn or "").strip()
    if membership_mode == "ad" and group_base:
        escaped_dn = _ldap_escape_filter(user_dn)
        filter_candidates = [
            f"(&(objectClass=group)(member:1.2.840.113556.1.4.1941:={escaped_dn}))",
            f"(&(objectClass=group)(member={escaped_dn}))",
        ]
        for filter_text in filter_candidates:
            try:
                found = service_conn.search(
                    search_base=group_base,
                    search_filter=filter_text,
                    search_scope=ldap3_module.SUBTREE,
                    attributes=["distinguishedName", "cn"],
                )
                if found and service_conn.entries:
                    for entry in service_conn.entries:
                        dn = str(getattr(entry, "entry_dn", "") or "").strip()
                        if dn:
                            groups.add(dn.lower())
                        try:
                            cn_values = list(entry["cn"].values)
                        except Exception:
                            cn_values = []
                        for cn in cn_values:
                            name = str(cn or "").strip()
                            if name:
                                groups.add(name.lower())
                    break
            except Exception:
                continue
    elif membership_mode == "memberof" and group_base:
        escaped_dn = _ldap_escape_filter(user_dn)
        filter_text = f"(&(objectClass=group)(member={escaped_dn}))"
        try:
            found = service_conn.search(
                search_base=group_base,
                search_filter=filter_text,
                search_scope=ldap3_module.SUBTREE,
                attributes=["distinguishedName", "cn"],
            )
            if found and service_conn.entries:
                for entry in service_conn.entries:
                    dn = str(getattr(entry, "entry_dn", "") or "").strip()
                    if dn:
                        groups.add(dn.lower())
                    try:
                        cn_values = list(entry["cn"].values)
                    except Exception:
                        cn_values = []
                    for cn in cn_values:
                        name = str(cn or "").strip()
                        if name:
                            groups.add(name.lower())
        except Exception:
            pass

    return sorted(groups)


def _ldap_authenticate(conn: Connection, username: str, password: str, *, ldap_secret_key: str) -> AuthenticatedUser | None:
    if not username or not password:
        return None

    try:
        import ldap3  # type: ignore
    except Exception:
        return None

    sources = conn.execute(
        select(
            ldap_sources.c.id,
            ldap_sources.c.name,
            ldap_sources.c.hostname,
            ldap_sources.c.port,
            ldap_sources.c.protocol,
            ldap_sources.c.verify_certs,
            ldap_sources.c.bind_dn,
            ldap_sources.c.bind_password,
            ldap_sources.c.base_dn,
            ldap_sources.c.group_base_dn,
            ldap_sources.c.group_membership,
            ldap_sources.c.ldap_filter,
            ldap_sources.c.attr_username,
            ldap_sources.c.is_active,
        )
        .where(ldap_sources.c.is_active.is_(True))
        .order_by(ldap_sources.c.name)
    ).all()

    for source in sources:
        tls_ctx = ldap3.Tls(validate=ssl.CERT_REQUIRED if source.verify_certs else ssl.CERT_NONE)
        server = ldap3.Server(
            source.hostname,
            port=int(source.port),
            use_ssl=str(source.protocol).lower() == "ldaps",
            tls=tls_ctx,
            get_info=ldap3.NONE,
            connect_timeout=5,
        )

        bind_dn = str(source.bind_dn or "").strip() or None
        bind_password = _decrypt_ldap_bind_password(source.bind_password, secret_value=ldap_secret_key)
        try:
            service_conn = ldap3.Connection(
                server,
                user=bind_dn,
                password=bind_password,
                authentication=ldap3.SIMPLE if bind_dn else ldap3.ANONYMOUS,
                auto_bind=ldap3.AUTO_BIND_NO_TLS,
            )
        except Exception:
            continue

        search_attr = str(source.attr_username or "sAMAccountName")
        base_filter = str(source.ldap_filter or "(objectClass=person)")
        escaped_username = _ldap_escape_filter(username)
        search_filter = f"(&{base_filter}({search_attr}={escaped_username}))"

        search_ok = service_conn.search(
            search_base=str(source.base_dn),
            search_filter=search_filter,
            search_scope=ldap3.SUBTREE,
            attributes=[search_attr],
        )
        if not search_ok or not service_conn.entries:
            service_conn.unbind()
            continue

        entry = service_conn.entries[0]
        user_dn = entry.entry_dn
        user_groups = _ldap_user_groups(service_conn, source, user_dn, ldap3)
        ldap_username = username
        try:
            values = list(entry[search_attr].values)
            if values:
                ldap_username = str(values[0])
        except Exception:
            pass
        service_conn.unbind()

        try:
            user_conn = ldap3.Connection(
                server,
                user=user_dn,
                password=password,
                authentication=ldap3.SIMPLE,
                auto_bind=ldap3.AUTO_BIND_NO_TLS,
            )
            ok = user_conn.bind()
            user_conn.unbind()
            if not ok:
                continue
        except Exception:
            continue

        normalized_username = ldap_username.strip()
        if not normalized_username:
            continue

        access_row = conn.execute(
            select(
                ldap_user_access.c.id,
                ldap_user_access.c.readonly,
                ldap_user_access.c.is_active,
            ).where(ldap_user_access.c.username == normalized_username)
        ).one_or_none()

        group_rule = conn.execute(
            select(
                ldap_group_role_mappings.c.id,
                ldap_group_role_mappings.c.readonly,
            )
            .where(
                and_(
                    ldap_group_role_mappings.c.source_id == source.id,
                    ldap_group_role_mappings.c.is_active.is_(True),
                    ldap_group_role_mappings.c.group_name.in_(user_groups),
                )
            )
            .order_by(ldap_group_role_mappings.c.id)
        ).one_or_none() if user_groups else None

        default_readonly = bool(group_rule.readonly) if group_rule is not None else True

        if access_row is None:
            conn.execute(
                ldap_user_access.insert().values(
                    username=normalized_username,
                    source_id=source.id,
                    readonly=default_readonly,
                    is_active=True,
                    last_login_at=func.now(),
                )
            )
            access_row = conn.execute(
                select(
                    ldap_user_access.c.id,
                    ldap_user_access.c.readonly,
                    ldap_user_access.c.is_active,
                ).where(ldap_user_access.c.username == normalized_username)
            ).one()
            log_audit_entry(
                conn,
                "ldap",
                "ldap_user_access",
                normalized_username,
                "create",
                {
                    "readonly": default_readonly,
                    "is_active": True,
                    "source": source.name,
                    "group_rule_id": group_rule.id if group_rule is not None else None,
                },
            )
        else:
            conn.execute(
                ldap_user_access.update()
                .where(ldap_user_access.c.id == access_row.id)
                .values(source_id=source.id, last_login_at=func.now(), changed_at=func.now())
            )

        if not access_row.is_active:
            return None

        return AuthenticatedUser(username=normalized_username, readonly=bool(access_row.readonly))

    return None


def normalize_operatingsystem_name(value: str) -> str:
    return value.strip().lower()


def normalize_aliases(values: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        alias = str(item or "").strip()
        if not alias:
            continue
        key = alias.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(alias)
    return normalized


def aliases_to_db(values: list[str]) -> str:
    return json.dumps(normalize_aliases(values), ensure_ascii=True)


def aliases_from_db(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return normalize_aliases([str(item) for item in parsed])


def ensure_datatype_exists(conn: Connection, datatype_name: str) -> None:
    exists = conn.execute(
        select(datatypes.c.id).where(datatypes.c.name == datatype_name)
    ).scalar_one_or_none()
    if exists is None:
        raise HTTPException(status_code=400, detail=f"Unknown data_type '{datatype_name}'")


# Keep in sync with tuxcmdb-webui/webui/forms.py's DatatypeForm builtin_validator choices.
BUILTIN_VALIDATORS: tuple[str, ...] = ("integer", "ipv4", "ipv6", "subnet", "boolean")


def validate_by_builtin(value: str, builtin_name: str) -> bool:
    if builtin_name == "ipv4":
        try:
            ipaddress.IPv4Address(value)
            return True
        except ValueError:
            return False
    if builtin_name == "ipv6":
        try:
            ipaddress.IPv6Address(value)
            return True
        except ValueError:
            return False
    if builtin_name == "subnet":
        try:
            ipaddress.ip_network(value, strict=True)
            return True
        except ValueError:
            return False
    if builtin_name == "boolean":
        return value.strip().lower() in {"true", "false", "1", "0", "yes", "no", "on", "off"}
    if builtin_name == "integer":
        return re.fullmatch(r"^[+-]?\d+$", value.strip()) is not None
    raise HTTPException(status_code=500, detail=f"Unsupported builtin validator '{builtin_name}'")


def validate_attribute_value(
    conn: Connection, data_type: str, value: str | None, *, allow_scripts: bool = False, ldap_secret_key: str = "",
) -> None:
    if value is None:
        return

    row = conn.execute(
        select(
            datatypes.c.name,
            datatypes.c.regex_pattern,
            datatypes.c.builtin_validator,
            datatypes.c.allowed_values,
            datatypes.c.external_datasource_id,
        ).where(datatypes.c.name == data_type)
    ).one_or_none()

    if row is None:
        raise HTTPException(status_code=400, detail=f"Unknown data_type '{data_type}'")

    if row.builtin_validator and not validate_by_builtin(value, row.builtin_validator):
        raise HTTPException(status_code=400, detail=f"Value '{value}' is not valid for data_type '{data_type}'")

    if row.regex_pattern:
        try:
            if re.fullmatch(row.regex_pattern, value) is None:
                raise HTTPException(status_code=400, detail=f"Value '{value}' is not valid for data_type '{data_type}'")
        except re.error as exc:
            raise HTTPException(status_code=500, detail=f"Invalid regex for data_type '{data_type}'") from exc

    allowed_values = aliases_from_db(row.allowed_values)
    if allowed_values and value.strip().lower() not in {item.lower() for item in allowed_values}:
        raise HTTPException(status_code=400, detail=f"Value '{value}' is not one of the allowed values for data_type '{data_type}'")

    if row.external_datasource_id:
        datasource_values = get_external_datasource_values(
            conn, row.external_datasource_id, allow_scripts=allow_scripts, ldap_secret_key=ldap_secret_key,
        )
        if value.strip().lower() not in {item.lower() for item in datasource_values}:
            raise HTTPException(status_code=400, detail=f"Value '{value}' is not one of the allowed values for data_type '{data_type}'")


def resolve_supported_operatingsystem_ids(conn: Connection, names: list[str]) -> list[int]:
    normalized_names = [
        normalize_operatingsystem_name(name)
        for name in names
        if str(name).strip() and normalize_operatingsystem_name(name) != DEFAULT_FETCHMETHOD_OS
    ]
    if not normalized_names:
        return []

    rows = conn.execute(
        select(operatingsystems.c.id, operatingsystems.c.name).where(operatingsystems.c.name.in_(normalized_names))
    ).all()
    found = {row.name: row.id for row in rows}
    missing = sorted(name for name in normalized_names if name not in found)
    if missing:
        raise HTTPException(status_code=400, detail=f"Unknown operatingsystems: {', '.join(missing)}")
    return [found[name] for name in normalized_names]


def normalize_fetchmethods(fetchmethods: list[AttributeFetchMethodIn]) -> list[AttributeFetchMethodIn]:
    normalized: list[AttributeFetchMethodIn] = []
    seen: set[str] = set()
    os_to_command: dict[str, str] = {}
    has_default = False
    for item in fetchmethods:
        command = item.command.strip()
        if not command:
            continue
        key = command.lower()
        if key in seen:
            raise HTTPException(status_code=400, detail=f"Duplicate fetch method command '{command}'")
        seen.add(key)

        supported_operatingsystems: list[str] = []
        seen_os_for_command: set[str] = set()
        for raw_name in item.supported_operatingsystems:
            os_name = normalize_operatingsystem_name(raw_name)
            if not os_name or os_name in seen_os_for_command:
                continue
            seen_os_for_command.add(os_name)

            existing_command = os_to_command.get(os_name)
            if existing_command and existing_command != command:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Operating system '{os_name}' is already assigned to fetch method "
                        f"'{existing_command}'. Each OS can only belong to one fetch method per attribute."
                    ),
                )
            os_to_command[os_name] = command
            if os_name == DEFAULT_FETCHMETHOD_OS:
                has_default = True
            supported_operatingsystems.append(os_name)

        normalized.append(
            AttributeFetchMethodIn(
                command=command,
                supported_operatingsystems=supported_operatingsystems,
                needs_privilege=item.needs_privilege,
            )
        )

    return normalized


def replace_attribute_fetchmethods(conn: Connection, attribute_id: int, fetchmethods: list[AttributeFetchMethodIn]) -> None:
    conn.execute(
        attribute_fetchmethods.delete().where(attribute_fetchmethods.c.attribute_id == attribute_id)
    )

    normalized_fetchmethods = normalize_fetchmethods(fetchmethods)
    for item in normalized_fetchmethods:
        is_default = DEFAULT_FETCHMETHOD_OS in {
            normalize_operatingsystem_name(name) for name in item.supported_operatingsystems
        }
        supported_os_ids = resolve_supported_operatingsystem_ids(conn, item.supported_operatingsystems)
        insert_result = conn.execute(
            attribute_fetchmethods.insert().values(
                attribute_id=attribute_id,
                command=item.command,
                is_default=is_default,
                needs_privilege=item.needs_privilege,
            )
        )
        fetchmethod_id = insert_result.inserted_primary_key[0]
        if supported_os_ids:
            conn.execute(
                attribute_fetchmethod_operatingsystems.insert(),
                [
                    {"fetchmethod_id": fetchmethod_id, "operatingsystem_id": operatingsystem_id}
                    for operatingsystem_id in supported_os_ids
                ],
            )


def fetch_fetchmethods_for_attributes(conn: Connection, attribute_ids: list[int]) -> dict[int, list[AttributeFetchMethodOut]]:
    if not attribute_ids:
        return {}

    rows = conn.execute(
        select(
            attribute_fetchmethods.c.attribute_id,
            attribute_fetchmethods.c.id.label("fetchmethod_id"),
            attribute_fetchmethods.c.command,
            attribute_fetchmethods.c.is_default,
            attribute_fetchmethods.c.needs_privilege,
            operatingsystems.c.name,
        )
        .outerjoin(
            attribute_fetchmethod_operatingsystems,
            attribute_fetchmethod_operatingsystems.c.fetchmethod_id == attribute_fetchmethods.c.id,
        )
        .outerjoin(
            operatingsystems,
            operatingsystems.c.id == attribute_fetchmethod_operatingsystems.c.operatingsystem_id,
        )
        .where(attribute_fetchmethods.c.attribute_id.in_(attribute_ids))
        .order_by(attribute_fetchmethods.c.attribute_id, attribute_fetchmethods.c.id, operatingsystems.c.name)
    ).all()

    grouped: dict[tuple[int, int], dict[str, Any]] = {}
    for row in rows:
        key = (row.attribute_id, row.fetchmethod_id)
        if key not in grouped:
            grouped[key] = {
                "command": row.command,
                "needs_privilege": row.needs_privilege,
                "supported_operatingsystems": [],
            }
        if row.name:
            grouped[key]["supported_operatingsystems"].append(row.name)
        if row.is_default and DEFAULT_FETCHMETHOD_OS not in grouped[key]["supported_operatingsystems"]:
            grouped[key]["supported_operatingsystems"].append(DEFAULT_FETCHMETHOD_OS)

    out: dict[int, list[AttributeFetchMethodOut]] = {attribute_id: [] for attribute_id in attribute_ids}
    for (attribute_id, _fetchmethod_id), item in grouped.items():
        out.setdefault(attribute_id, []).append(AttributeFetchMethodOut(**item))

    return out


def to_attribute_out(row: Any, fetchmethods: list[AttributeFetchMethodOut] | None = None) -> AttributeOut:
    return AttributeOut(
        id=row.id,
        name=row.name,
        data_type=row.data_type,
        allow_multiple=row.allow_multiple,
        immutable=row.immutable,
        inventory_group=row.inventory_group,
        description=row.description,
        fetchmethods=fetchmethods or [],
        created_at=row.created_at,
        changed_at=row.changed_at,
    )


def to_operatingsystem_out(row: Any) -> OperatingSystemOut:
    return OperatingSystemOut(
        id=row.id,
        name=row.name,
        description=row.description,
        aliases=aliases_from_db(row.aliases),
        created_at=row.created_at,
        changed_at=row.changed_at,
    )


def to_datatype_out(row: Any) -> DatatypeOut:
    return DatatypeOut(
        id=row.id,
        name=row.name,
        description=row.description,
        regex_pattern=row.regex_pattern,
        builtin_validator=row.builtin_validator,
        allowed_values=aliases_from_db(row.allowed_values) or None,
        external_datasource_id=row.external_datasource_id,
        created_at=row.created_at,
        changed_at=row.changed_at,
    )


def to_hypervisor_filter_out(row: Any) -> HypervisorFilterOut:
    return HypervisorFilterOut(
        id=row.id,
        cluster_id=row.cluster_id,
        filter_type=row.filter_type,
        key=row.key,
        values=aliases_from_db(row.values_json),
        created_at=row.created_at,
        changed_at=row.changed_at,
    )


def _external_datasource_config_to_db(
    payload: ExternalDatasourceCreate, *, existing_config: dict[str, Any] | None, ldap_secret_key: str,
) -> dict[str, Any]:
    if payload.source_type == "url":
        return {"url": payload.url.strip(), "verify_ssl": payload.verify_ssl}  # type: ignore[union-attr]
    if payload.source_type == "file":
        return {"file_path": payload.file_path.strip()}  # type: ignore[union-attr]
    if payload.source_type == "script":
        return {
            "interpreter": payload.script_interpreter,
            "mode": payload.script_mode,
            "code": payload.script_code if payload.script_mode == "inline" else None,
            "path": payload.script_path.strip() if payload.script_mode == "file" and payload.script_path else None,
        }
    # ldap
    if payload.ldap_source_id is not None:
        return {"ldap_source_id": payload.ldap_source_id, "attribute": payload.ldap_attribute.strip()}  # type: ignore[union-attr]
    bind_password = payload.ldap_bind_password
    if bind_password:
        encrypted_password = _encrypt_ldap_bind_password(bind_password, secret_value=ldap_secret_key)
    else:
        encrypted_password = (existing_config or {}).get("bind_password")
    return {
        "hostname": payload.ldap_hostname.strip() if payload.ldap_hostname else None,  # type: ignore[union-attr]
        "port": payload.ldap_port,
        "protocol": payload.ldap_protocol,
        "verify_certs": payload.ldap_verify_certs,
        "bind_dn": payload.ldap_bind_dn or None,
        "bind_password": encrypted_password,
        "base_dn": payload.ldap_base_dn.strip() if payload.ldap_base_dn else None,  # type: ignore[union-attr]
        "ldap_filter": payload.ldap_filter,
        "attribute": payload.ldap_attribute.strip(),  # type: ignore[union-attr]
    }


def _external_datasource_config_for_out(config: dict[str, Any]) -> dict[str, Any]:
    """Redact secrets (e.g. ldap bind_password) before returning config over the API."""
    safe = dict(config)
    if "bind_password" in safe:
        safe["bind_password_set"] = bool(safe.pop("bind_password"))
    return safe


def to_external_datasource_out(row: Any) -> ExternalDatasourceOut:
    return ExternalDatasourceOut(
        id=row.id,
        name=row.name,
        source_type=row.source_type,
        cache_ttl_seconds=row.cache_ttl_seconds,
        config=_external_datasource_config_for_out(json.loads(row.config_json)),
        cached_values=json.loads(row.cached_values_json) if row.cached_values_json else None,
        cached_at=row.cached_at,
        last_error=row.last_error,
        created_at=row.created_at,
        changed_at=row.changed_at,
    )


def get_external_datasource_values(
    conn: Connection, datasource_id: int, *, allow_scripts: bool, ldap_secret_key: str, force_refresh: bool = False,
) -> list[str]:
    """Returns the current (possibly cached) allowed-value list for a datasource, refetching if the cache is stale."""
    row = conn.execute(
        select(
            external_datasources.c.id, external_datasources.c.source_type, external_datasources.c.config_json,
            external_datasources.c.cache_ttl_seconds, external_datasources.c.cached_values_json, external_datasources.c.cached_at,
        ).where(external_datasources.c.id == datasource_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=400, detail=f"External datasource {datasource_id} not found")

    is_stale = (
        force_refresh
        or row.cached_at is None
        or row.cached_values_json is None
        or (datetime.now(row.cached_at.tzinfo) - row.cached_at).total_seconds() > row.cache_ttl_seconds
    )
    if not is_stale:
        return json.loads(row.cached_values_json)

    config = json.loads(row.config_json)
    values, error = fetch_external_datasource_values(
        conn, row.source_type, config, allow_scripts=allow_scripts, ldap_secret_key=ldap_secret_key,
    )
    if values is not None:
        conn.execute(
            external_datasources.update().where(external_datasources.c.id == datasource_id).values(
                cached_values_json=aliases_to_db(values), cached_at=func.now(), last_error=None,
            )
        )
        return values

    conn.execute(
        external_datasources.update().where(external_datasources.c.id == datasource_id).values(last_error=error)
    )
    if row.cached_values_json is not None:
        # Serve the last-known-good list rather than hard-failing every assignment
        # just because the source is temporarily unreachable.
        return json.loads(row.cached_values_json)
    raise HTTPException(status_code=502, detail=f"External datasource fetch failed: {error}")


def _vm_matches_hypervisor_filter(vm: dict[str, Any], key: str, patterns: list[str]) -> bool:
    if key not in vm or vm[key] is None:
        return False
    vm_value = str(vm[key]).lower()
    return any(fnmatch.fnmatch(vm_value, str(pattern).lower()) for pattern in patterns)


def apply_hypervisor_vm_filters(vms: list[dict[str, Any]], filter_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Start from every VM, drop ones matched by an 'exclude' filter, then re-add any
    that also match an 'include' filter (includes override excludes, not a whitelist)."""
    excludes = [row for row in filter_rows if row["filter_type"] == "exclude"]
    includes = [row for row in filter_rows if row["filter_type"] == "include"]
    if not excludes and not includes:
        return vms

    kept: list[dict[str, Any]] = []
    for vm in vms:
        if not isinstance(vm, dict):
            kept.append(vm)
            continue
        excluded = any(_vm_matches_hypervisor_filter(vm, row["key"], row["values"]) for row in excludes)
        included = any(_vm_matches_hypervisor_filter(vm, row["key"], row["values"]) for row in includes)
        if not excluded or included:
            kept.append(vm)
    return kept


def normalize_enum_values(values: list[str]) -> list[str]:
    # Allowed values are free-form (spaces, punctuation, etc.); only collapse
    # whitespace runs and dedupe case-insensitively, keep the original casing.
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        value = re.sub(r"\s+", " ", str(item or "")).strip()
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(value)
    return normalized


def ensure_single_validation_mode(
    builtin_validator: str | None, regex_pattern: str | None, allowed_values: list[str],
    external_datasource_id: int | None = None,
) -> None:
    modes_set = sum([bool(builtin_validator), bool(regex_pattern), bool(allowed_values), bool(external_datasource_id)])
    if modes_set > 1:
        raise HTTPException(
            status_code=400,
            detail="Only one of builtin_validator, regex_pattern, allowed_values, or external_datasource_id may be set",
        )


def latest_assignment_subquery():
    return (
        select(
            assignments.c.asset_id,
            assignments.c.attribute_id,
            func.max(assignments.c.id).label("latest_id"),
        )
        .group_by(assignments.c.asset_id, assignments.c.attribute_id)
        .subquery()
    )


def fetch_current_attributes_for_assets(conn: Connection, asset_ids: list[int]) -> dict[int, list[AssignedAttributeOut]]:
    if not asset_ids:
        return {}

    history_counts = {
        (row.asset_id, row.attribute_id): row.history_count
        for row in conn.execute(
            select(
                assignments.c.asset_id,
                assignments.c.attribute_id,
                func.count(assignments.c.id).label("history_count"),
            )
            .where(assignments.c.asset_id.in_(asset_ids))
            .group_by(assignments.c.asset_id, assignments.c.attribute_id)
        ).all()
    }

    rows = conn.execute(
        select(
            assignments.c.asset_id,
            assignments.c.attribute_id,
            assignments.c.value,
            assignments.c.assigned_at,
            attributes.c.name,
            attributes.c.allow_multiple,
            assignments.c.id,
        )
        .join(attributes, attributes.c.id == assignments.c.attribute_id)
        .where(assignments.c.asset_id.in_(asset_ids), assignments.c.assigned.is_(True))
        .order_by(assignments.c.asset_id, attributes.c.name, assignments.c.assigned_at, assignments.c.id)
    ).all()

    out: dict[int, list[AssignedAttributeOut]] = {asset_id: [] for asset_id in asset_ids}
    singleton_rows: dict[tuple[int, int], Any] = {}
    for row in rows:
        if row.allow_multiple:
            out[row.asset_id].append(
                AssignedAttributeOut(
                    attribute_id=row.attribute_id,
                    name=row.name,
                    value=row.value,
                    assigned_at=row.assigned_at,
                    history_count=history_counts.get((row.asset_id, row.attribute_id), 1),
                )
            )
            continue

        singleton_rows[(row.asset_id, row.attribute_id)] = row

    for row in singleton_rows.values():
        out[row.asset_id].append(
            AssignedAttributeOut(
                attribute_id=row.attribute_id,
                name=row.name,
                value=row.value,
                assigned_at=row.assigned_at,
                history_count=history_counts.get((row.asset_id, row.attribute_id), 1),
            )
        )

    for asset_id, attributes_list in out.items():
        attributes_list.sort(key=lambda item: (item.name, item.assigned_at, item.attribute_id))
    return out


def apply_assignment_policy(conn: Connection, asset_id: int, attribute_row: Any) -> None:
    if attribute_row.allow_multiple:
        return

    conn.execute(
        assignments.update()
        .where(
            assignments.c.asset_id == asset_id,
            assignments.c.attribute_id == attribute_row.id,
            assignments.c.assigned.is_(True),
        )
        .values(assigned=False, changed_at=func.now())
    )


def has_same_active_assignment(conn: Connection, asset_id: int, attribute_id: int, value: str | None) -> bool:
    normalized_value = normalize_assignment_value(value)
    normalized_db_value = func.replace(
        func.replace(func.coalesce(assignments.c.value, ""), "\r\n", "\n"),
        "\r",
        "\n",
    )

    if normalized_value is None:
        value_match_clause = assignments.c.value.is_(None)
    else:
        value_match_clause = normalized_db_value == normalized_value

    existing = conn.execute(
        select(assignments.c.id)
        .where(
            assignments.c.asset_id == asset_id,
            assignments.c.attribute_id == attribute_id,
            assignments.c.assigned.is_(True),
            value_match_clause,
        )
        .limit(1)
    ).scalar_one_or_none()
    return existing is not None


def get_assets_for_transfer(conn: Connection, asset_ids: set[int]) -> dict[int, Any]:
    if not asset_ids:
        return {}
    rows = conn.execute(
        select(
            assets.c.id,
            assets.c.assetname,
            assets.c.operatingsystem_id,
            assets.c.approved,
            assets.c.systempass_hash,
            assets.c.active,
        )
        .where(assets.c.id.in_(asset_ids))
        .with_for_update()
    ).all()
    return {row.id: row for row in rows}


def transfer_asset_data(conn: Connection, source: Any, target: Any) -> dict[str, Any]:
    target_rows = conn.execute(
        select(
            assignments.c.attribute_id,
            assignments.c.value,
            attributes.c.allow_multiple,
        )
        .join(attributes, attributes.c.id == assignments.c.attribute_id)
        .where(assignments.c.asset_id == target.id, assignments.c.assigned.is_(True))
    ).all()
    target_attribute_ids = {row.attribute_id for row in target_rows}
    target_values = {
        (row.attribute_id, normalize_assignment_value(row.value))
        for row in target_rows
        if row.allow_multiple
    }

    source_rows = conn.execute(
        select(
            assignments.c.attribute_id,
            assignments.c.value,
            attributes.c.name,
            attributes.c.allow_multiple,
        )
        .join(attributes, attributes.c.id == assignments.c.attribute_id)
        .where(assignments.c.asset_id == source.id, assignments.c.assigned.is_(True))
        .order_by(assignments.c.assigned_at, assignments.c.id)
    ).all()

    copied_by_attribute: dict[str, int] = {}
    for row in source_rows:
        normalized_value = normalize_assignment_value(row.value)
        if row.allow_multiple:
            value_key = (row.attribute_id, normalized_value)
            if value_key in target_values:
                continue
            target_values.add(value_key)
        elif row.attribute_id in target_attribute_ids:
            continue

        conn.execute(
            assignments.insert().values(
                asset_id=target.id,
                attribute_id=row.attribute_id,
                value=row.value,
                assigned=True,
            )
        )
        target_attribute_ids.add(row.attribute_id)
        copied_by_attribute[row.name] = copied_by_attribute.get(row.name, 0) + 1

    copied_operating_system = target.operatingsystem_id is None and source.operatingsystem_id is not None
    target_updates: dict[str, Any] = {"changed_at": func.now()}
    if copied_operating_system:
        target_updates["operatingsystem_id"] = source.operatingsystem_id
    conn.execute(assets.update().where(assets.c.id == target.id).values(**target_updates))
    conn.execute(
        assets.update()
        .where(assets.c.id == source.id)
        .values(active=False, changed_at=func.now())
    )

    return {
        "source_asset_id": source.id,
        "source_assetname": source.assetname,
        "target_asset_id": target.id,
        "target_assetname": target.assetname,
        "copied_attributes": copied_by_attribute,
        "copied_operating_system": copied_operating_system,
    }


def log_asset_transfer(conn: Connection, actor: str, workflow: str, details: dict[str, Any]) -> None:
    source_details = {**details, "workflow": workflow, "role": "source"}
    target_details = {**details, "workflow": workflow, "role": "target"}
    log_audit_entry(conn, actor, "asset", details["source_assetname"], "merge_source", source_details)
    log_audit_entry(conn, actor, "asset", details["target_assetname"], "merge_target", target_details)


def log_audit_entry(
    conn: Connection,
    actor_username: str,
    entity_type: str,
    entity_ref: str,
    action: str,
    details: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        audit_log.insert().values(
            actor_username=actor_username,
            entity_type=entity_type,
            entity_ref=entity_ref,
            action=action,
            details=json.dumps(details, sort_keys=True, default=str) if details is not None else None,
        )
    )


def build_asset_out(rows: list[Any], conn: Connection) -> list[AssetOut]:
    asset_ids = [row.id for row in rows]
    attrs_by_asset = fetch_current_attributes_for_assets(conn, asset_ids)
    errors_by_asset: dict[int, list[AgentAttributeErrorOut]] = {}
    if asset_ids:
        for error in conn.execute(
            select(
                agent_attribute_errors.c.asset_id, agent_attribute_errors.c.attribute_id,
                attributes.c.name, agent_attribute_errors.c.reason, agent_attribute_errors.c.reported_at,
            ).join(attributes, attributes.c.id == agent_attribute_errors.c.attribute_id)
            .where(agent_attribute_errors.c.asset_id.in_(asset_ids))
        ):
            errors_by_asset.setdefault(error.asset_id, []).append(AgentAttributeErrorOut(
                attribute_id=error.attribute_id, attribute_name=error.name,
                reason=error.reason, reported_at=error.reported_at,
            ))
    return [
        AssetOut(
            id=row.id,
            assetname=row.assetname,
            approved=row.approved,
            active=row.active,
            last_checkin_at=row.last_checkin_at,
            created_at=row.created_at,
            changed_at=row.changed_at,
            attributes=attrs_by_asset.get(row.id, []),
            invalid_attributes=errors_by_asset.get(row.id, []),
        )
        for row in rows
    ]


def escape_like_prefix(value: str) -> str:
    return value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def parse_filter_boolean(value: str, field_name: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on", "active"}:
        return True
    if normalized in {"0", "false", "no", "off", "inactive", "decommissioned"}:
        return False
    raise HTTPException(status_code=400, detail=f"Invalid boolean value '{value}' for {field_name}")


def compile_filter(expression: Predicate | FilterNot | FilterAnd | FilterOr):
    if isinstance(expression, Predicate):
        if expression.name in {"asset", "assetname", "hostname", "name"}:
            return func.lower(assets.c.assetname).like(
                escape_like_prefix(expression.value),
                escape="\\",
            )
        if expression.name in {"active", "status"}:
            return assets.c.active.is_(parse_filter_boolean(expression.value, expression.name))

        assignment_matches = (
            select(1)
            .select_from(
                assignments.join(attributes, attributes.c.id == assignments.c.attribute_id)
            )
            .where(
                assignments.c.asset_id == assets.c.id,
                assignments.c.assigned.is_(True),
                attributes.c.name == expression.name,
                func.lower(func.coalesce(assignments.c.value, "")).like(
                    escape_like_prefix(expression.value),
                    escape="\\",
                ),
            )
            .correlate(assets)
        )
        return exists(assignment_matches)
    if isinstance(expression, FilterNot):
        return not_(compile_filter(expression.operand))
    if isinstance(expression, FilterAnd):
        return and_(compile_filter(expression.left), compile_filter(expression.right))
    return or_(compile_filter(expression.left), compile_filter(expression.right))


def build_asset_select(filter_source: str | None, active: bool | None):
    stmt = select(
        assets.c.id,
        assets.c.assetname,
        assets.c.approved,
        assets.c.active,
        assets.c.last_checkin_at,
        assets.c.created_at,
        assets.c.changed_at,
    )
    if active is not None:
        stmt = stmt.where(assets.c.active.is_(active))
    if filter_source is not None:
        try:
            expression = parse_filter(filter_source)
        except FilterSyntaxError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        stmt = stmt.where(compile_filter(expression))
    return stmt


def sanitize_inventory_group(value: str) -> str | None:
    group_name = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    if not group_name:
        return None
    if group_name[0].isdigit() or group_name in {"all", "ungrouped", "_meta"}:
        group_name = f"_{group_name}"
    return group_name


def build_inventory(rows: list[Any], conn: Connection) -> dict[str, Any]:
    assetnames = {row.id: row.assetname for row in rows}
    current: dict[int, dict[str, tuple[Any, bool]]] = {row.id: {} for row in rows}
    if assetnames:
        assignment_rows = conn.execute(
            select(
                assignments.c.asset_id,
                assignments.c.value,
                assignments.c.assigned_at,
                assignments.c.id,
                attributes.c.name,
                attributes.c.allow_multiple,
                attributes.c.inventory_group,
            )
            .join(attributes, attributes.c.id == assignments.c.attribute_id)
            .where(
                assignments.c.asset_id.in_(assetnames),
                assignments.c.assigned.is_(True),
            )
            .order_by(assignments.c.asset_id, attributes.c.name, assignments.c.assigned_at, assignments.c.id)
        ).all()

        for assignment in assignment_rows:
            asset_values = current[assignment.asset_id]
            if assignment.allow_multiple:
                existing = asset_values.get(assignment.name)
                values = existing[0] if existing is not None else []
                values.append(assignment.value)
                asset_values[assignment.name] = (values, assignment.inventory_group)
            else:
                asset_values[assignment.name] = (
                    assignment.value,
                    assignment.inventory_group,
                )

    hostvars: dict[str, dict[str, Any]] = {}
    best_rank: dict[str, tuple[int, int]] = {}
    groups: dict[str, set[str]] = {}
    for row in rows:
        values = current[row.id]
        variables = {name: value for name, (value, _) in values.items()}
        variables.update(
            {
                "tuxcmdb_id": row.id,
                "tuxcmdb_active": row.active,
                "tuxcmdb_approved": row.approved,
                "tuxcmdb_created_at": row.created_at,
                "tuxcmdb_changed_at": row.changed_at,
            }
        )
        # A manual and a pending agent asset can share a name until merged/approved;
        # prefer the non-pending one so a brand-new registration doesn't shadow it.
        rank = (0 if row.approved != APPROVAL_PENDING else 1, row.id)
        if row.assetname not in best_rank or rank < best_rank[row.assetname]:
            hostvars[row.assetname] = variables
            best_rank[row.assetname] = rank

        for value, inventory_group in values.values():
            if not inventory_group:
                continue
            group_values = value if isinstance(value, list) else [value]
            for group_value in group_values:
                if group_value is None:
                    continue
                group_name = sanitize_inventory_group(str(group_value))
                if group_name is not None:
                    groups.setdefault(group_name, set()).add(row.assetname)

    inventory: dict[str, Any] = {
        "_meta": {"hostvars": hostvars},
        "all": {
            "hosts": sorted(hostvars),
            "vars": {},
            "children": sorted(groups),
        },
    }
    inventory.update(
        {group_name: {"hosts": sorted(group_hosts)} for group_name, group_hosts in sorted(groups.items())}
    )
    return inventory


def _new_systempass() -> str:
    return secrets.token_urlsafe(24)


def verify_agent_credentials(conn: Connection, asset_id: int, systempass: str) -> Any:
    row = conn.execute(
        select(
            assets.c.id,
            assets.c.assetname,
            assets.c.active,
            assets.c.approved,
            assets.c.systempass_hash,
        ).where(assets.c.id == asset_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    if not row.systempass_hash or not check_password_hash(row.systempass_hash, systempass):
        raise HTTPException(status_code=403, detail="Invalid asset credentials")
    return row


def _canonical_os_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").strip().lower())


def normalize_assignment_value(value: str | None) -> str | None:
    if value is None:
        return None
    return value.replace("\r\n", "\n").replace("\r", "\n")


def resolve_agent_operatingsystem_ids(conn: Connection, operating_system: str) -> list[int]:
    normalized_os = normalize_operatingsystem_name(operating_system)
    canonical_os = _canonical_os_key(normalized_os)
    if not normalized_os:
        return []

    rows = conn.execute(
        select(operatingsystems.c.id, operatingsystems.c.name, operatingsystems.c.aliases)
    ).all()

    matched_ids: list[int] = []
    for row in rows:
        keys = {
            normalize_operatingsystem_name(row.name),
            _canonical_os_key(row.name),
        }
        for alias in aliases_from_db(row.aliases):
            keys.add(normalize_operatingsystem_name(alias))
            keys.add(_canonical_os_key(alias))

        if normalized_os in keys or canonical_os in keys:
            matched_ids.append(row.id)

    return matched_ids


def fetch_agent_tasks(conn: Connection, operating_system: str) -> list[AgentAttributeTaskOut]:
    matched_os_ids = resolve_agent_operatingsystem_ids(conn, operating_system)
    rows = conn.execute(
        select(
            attributes.c.id.label("attribute_id"),
            attributes.c.name,
            attributes.c.data_type,
            attributes.c.allow_multiple,
            attribute_fetchmethods.c.id.label("fetchmethod_id"),
            attribute_fetchmethods.c.command,
            attribute_fetchmethods.c.is_default,
            attribute_fetchmethods.c.needs_privilege,
            attribute_fetchmethod_operatingsystems.c.operatingsystem_id,
        )
        .join(attribute_fetchmethods, attribute_fetchmethods.c.attribute_id == attributes.c.id)
        .outerjoin(
            attribute_fetchmethod_operatingsystems,
            attribute_fetchmethod_operatingsystems.c.fetchmethod_id == attribute_fetchmethods.c.id,
        )
        .order_by(attributes.c.name, attribute_fetchmethods.c.command, attribute_fetchmethods.c.id)
    ).all()

    methods_by_attribute: dict[int, dict[int, dict[str, Any]]] = {}
    for row in rows:
        attr_methods = methods_by_attribute.setdefault(row.attribute_id, {})
        method = attr_methods.get(row.fetchmethod_id)
        if method is None:
            method = {
                "attribute_id": row.attribute_id,
                "attribute_name": row.name,
                "data_type": row.data_type,
                "allow_multiple": row.allow_multiple,
                "command": row.command,
                "is_default": bool(row.is_default),
                "needs_privilege": bool(row.needs_privilege),
                "os_ids": set(),
            }
            attr_methods[row.fetchmethod_id] = method
        if row.operatingsystem_id is not None:
            method["os_ids"].add(row.operatingsystem_id)

    matched_os_id_set = set(matched_os_ids)
    grouped: dict[str, AgentAttributeTaskOut] = {}
    for attr_methods in methods_by_attribute.values():
        if not attr_methods:
            continue
        method_rows = list(attr_methods.values())
        specific_rows = [
            item for item in method_rows if item["os_ids"] and item["os_ids"].intersection(matched_os_id_set)
        ]
        selected_rows = specific_rows if specific_rows else [item for item in method_rows if item["is_default"]]

        for item in selected_rows:
            key = item["attribute_name"]
            if key not in grouped:
                grouped[key] = AgentAttributeTaskOut(
                    attribute_id=item["attribute_id"],
                    attribute_name=item["attribute_name"],
                    data_type=item["data_type"],
                    allow_multiple=item["allow_multiple"],
                    commands=[],
                )
            if item["command"] not in [c.command for c in grouped[key].commands]:
                grouped[key].commands.append(
                    AgentCommandOut(command=item["command"], needs_privilege=item["needs_privilege"])
                )

    return list(grouped.values())


def ensure_hypervisor_cluster_columns(engine) -> None:
    inspector = inspect(engine)
    if "hypervisor_clusters" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("hypervisor_clusters")}
    if "attribute_id" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE hypervisor_clusters ADD COLUMN attribute_id INTEGER"))


def create_app(config_path: Path = DEFAULT_API_CONFIG) -> FastAPI:
    api_cfg = load_api_config(config_path)
    engine = create_db_engine(resolve_database_url(config_path))
    ldap_secret_key = str(
        api_cfg.get("ldap_bind_password_key")
        or os.getenv("TUXCMDB_API_LDAP_BIND_PASSWORD_KEY")
        or resolve_database_url(config_path)
    )
    # Scripts run with the API server's own OS privileges - disabled unless an operator
    # explicitly opts in, so installing TuxCMDB doesn't silently expose arbitrary RCE.
    allow_external_datasource_scripts = bool(
        api_cfg.get("allow_external_datasource_scripts")
        or os.getenv("TUXCMDB_API_ALLOW_EXTERNAL_DATASOURCE_SCRIPTS", "").strip().lower() in {"1", "true", "yes", "on"}
    )

    ensure_hypervisor_cluster_columns(engine)
    metadata.create_all(
        engine,
        tables=[
            hypervisor_clusters,
            hypervisor_filters,
            apiusers,
            datatypes,
            agent_attribute_errors,
            audit_log,
            ldap_sources,
            ldap_user_access,
            ldap_group_role_mappings,
            operatingsystems,
            attribute_fetchmethods,
            attribute_fetchmethod_operatingsystems,
        ],
    )
    default_datatypes = [
        {
            "name": "string",
            "description": "Any string (no validation)",
            "regex_pattern": None,
            "builtin_validator": None,
        },
        {
            "name": "integer",
            "description": "Signed integer validated by builtin parser",
            "regex_pattern": None,
            "builtin_validator": "integer",
        },
        {
            "name": "numeric",
            "description": "Signed integer or decimal number",
            "regex_pattern": r"^-?\\d+(?:\\.\\d+)?$",
            "builtin_validator": None,
        },
        {
            "name": "ipv4",
            "description": "IPv4 address validated with Python ipaddress",
            "regex_pattern": None,
            "builtin_validator": "ipv4",
        },
        {
            "name": "ipv6",
            "description": "IPv6 address validated with Python ipaddress",
            "regex_pattern": None,
            "builtin_validator": "ipv6",
        },
        {
            "name": "subnet",
            "description": "IPv4/IPv6 subnet in CIDR notation, for example 10.0.0.0/24",
            "regex_pattern": None,
            "builtin_validator": "subnet",
        },
        {
            "name": "boolean",
            "description": "Boolean value: true/false, 1/0, yes/no, on/off",
            "regex_pattern": None,
            "builtin_validator": "boolean",
        },
    ]
    with engine.begin() as conn:
        for row in default_datatypes:
            exists = conn.execute(select(datatypes.c.id).where(datatypes.c.name == row["name"])).scalar_one_or_none()
            if exists is None:
                conn.execute(datatypes.insert().values(**row))

        os_attribute_exists = conn.execute(
            select(attributes.c.id).where(attributes.c.name == "os")
        ).scalar_one_or_none()
        if os_attribute_exists is None:
            conn.execute(
                attributes.insert().values(
                    name="os",
                    data_type="string",
                    allow_multiple=False,
                    immutable=True,
                    description="Detected operating system",
                )
            )

    app = FastAPI(title="tuxcmdb-api", docs_url=None, redoc_url=None)

    def authenticate(credentials: HTTPBasicCredentials = Depends(security)) -> AuthenticatedUser:
        with engine.begin() as conn:
            row = conn.execute(
                select(
                    apiusers.c.username,
                    apiusers.c.password_hash,
                    apiusers.c.is_active,
                    apiusers.c.readonly,
                ).where(apiusers.c.username == credentials.username)
            ).one_or_none()

        is_valid_user = row is not None and row.is_active
        # Always run check_password_hash to prevent user enumeration via timing
        hash_to_check = row.password_hash if row is not None else "x" * 60
        password_ok = check_password_hash(hash_to_check, credentials.password)

        if is_valid_user and password_ok:
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid credentials",
                    headers={"WWW-Authenticate": 'Basic realm="tuxcmdb-api"'},
                )
            return AuthenticatedUser(username=row.username, readonly=row.readonly)

        with engine.begin() as conn:
            ldap_user = _ldap_authenticate(
                conn,
                credentials.username,
                credentials.password,
                ldap_secret_key=ldap_secret_key,
            )
        if ldap_user is not None:
            return ldap_user

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": 'Basic realm="tuxcmdb-api"'},
        )

    def require_write_access(user: AuthenticatedUser = Depends(authenticate)) -> AuthenticatedUser:
        if user.readonly:
            raise HTTPException(status_code=403, detail="User has readonly access")
        return user

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(status="ok")

    @app.get("/ok", response_model=OkResponse)
    def ok(user: AuthenticatedUser = Depends(authenticate)) -> OkResponse:
        return OkResponse(status="ok", user=user.username, readonly=user.readonly)

    @app.get("/v1/apiusers", response_model=list[APIUserOut])
    def list_apiusers(_: AuthenticatedUser = Depends(authenticate)) -> list[APIUserOut]:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    apiusers.c.id,
                    apiusers.c.username,
                    apiusers.c.name,
                    apiusers.c.description,
                    apiusers.c.is_active,
                    apiusers.c.readonly,
                    apiusers.c.created_at,
                    apiusers.c.changed_at,
                ).order_by(apiusers.c.username)
            ).all()
        return [APIUserOut(**row._mapping) for row in rows]

    @app.get("/v1/apiusers/{user_id}", response_model=APIUserOut)
    def get_apiuser(user_id: int, _: AuthenticatedUser = Depends(authenticate)) -> APIUserOut:
        with engine.connect() as conn:
            row = conn.execute(
                select(
                    apiusers.c.id,
                    apiusers.c.username,
                    apiusers.c.name,
                    apiusers.c.description,
                    apiusers.c.is_active,
                    apiusers.c.readonly,
                    apiusers.c.created_at,
                    apiusers.c.changed_at,
                ).where(apiusers.c.id == user_id)
            ).one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="API user not found")
        return APIUserOut(**row._mapping)

    @app.post("/v1/apiusers", response_model=APIUserOut, status_code=status.HTTP_201_CREATED)
    def create_apiuser(payload: APIUserCreate, _: AuthenticatedUser = Depends(require_write_access)) -> APIUserOut:
        username = normalize_apiuser_username(payload.username)
        with engine.begin() as conn:
            existing = conn.execute(
                select(apiusers.c.id).where(apiusers.c.username == username)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="API user already exists")

            insert_result = conn.execute(
                apiusers.insert().values(
                    username=username,
                    name=payload.name or None,
                    description=payload.description or None,
                    password_hash=generate_password_hash(payload.password),
                    is_active=payload.is_active,
                    readonly=payload.readonly,
                )
            )
            user_id = insert_result.inserted_primary_key[0]
            row = conn.execute(
                select(
                    apiusers.c.id,
                    apiusers.c.username,
                    apiusers.c.name,
                    apiusers.c.description,
                    apiusers.c.is_active,
                    apiusers.c.readonly,
                    apiusers.c.created_at,
                    apiusers.c.changed_at,
                ).where(apiusers.c.id == user_id)
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "apiuser",
                username,
                "create",
                {
                    "name": payload.name or None,
                    "description": payload.description or None,
                    "is_active": payload.is_active,
                    "readonly": payload.readonly,
                },
            )
        return APIUserOut(**row._mapping)

    @app.patch("/v1/apiusers/{user_id}", response_model=APIUserOut)
    def update_apiuser(user_id: int, payload: APIUserUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> APIUserOut:
        updates: dict[str, Any] = {}
        if payload.username is not None:
            updates["username"] = normalize_apiuser_username(payload.username)
        if payload.name is not None:
            updates["name"] = payload.name
        if payload.description is not None:
            updates["description"] = payload.description
        if payload.is_active is not None:
            updates["is_active"] = payload.is_active
        if payload.readonly is not None:
            updates["readonly"] = payload.readonly
        if payload.password:
            updates["password_hash"] = generate_password_hash(payload.password)

        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        updates["changed_at"] = func.now()

        with engine.begin() as conn:
            try:
                updated = conn.execute(
                    apiusers.update().where(apiusers.c.id == user_id).values(**updates)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="API user already exists") from exc

            if updated.rowcount == 0:
                raise HTTPException(status_code=404, detail="API user not found")

            row = conn.execute(
                select(
                    apiusers.c.id,
                    apiusers.c.username,
                    apiusers.c.name,
                    apiusers.c.description,
                    apiusers.c.is_active,
                    apiusers.c.readonly,
                    apiusers.c.created_at,
                    apiusers.c.changed_at,
                ).where(apiusers.c.id == user_id)
            ).one()

            log_audit_entry(
                conn,
                _.username,
                "apiuser",
                row.username,
                "update",
                {
                    "name": row.name,
                    "description": row.description,
                    "is_active": row.is_active,
                    "readonly": row.readonly,
                    "password_changed": bool(payload.password),
                },
            )
        return APIUserOut(**row._mapping)

    @app.delete("/v1/apiusers/{user_id}", response_model=MessageResponse)
    def delete_apiuser(user_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(apiusers.c.id, apiusers.c.username).where(apiusers.c.id == user_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="API user not found")

            conn.execute(apiusers.delete().where(apiusers.c.id == user_id))
            log_audit_entry(conn, _.username, "apiuser", row.username, "delete")

        return MessageResponse(status="ok", message="API user deleted")

    @app.get("/v1/ldap/sources", response_model=list[LDAPSourceOut])
    def list_ldap_sources(_: AuthenticatedUser = Depends(authenticate)) -> list[LDAPSourceOut]:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    ldap_sources.c.id,
                    ldap_sources.c.name,
                    ldap_sources.c.hostname,
                    ldap_sources.c.port,
                    ldap_sources.c.protocol,
                    ldap_sources.c.verify_certs,
                    ldap_sources.c.server_type,
                    ldap_sources.c.bind_dn,
                    ldap_sources.c.bind_password,
                    ldap_sources.c.base_dn,
                    ldap_sources.c.group_base_dn,
                    ldap_sources.c.group_membership,
                    ldap_sources.c.ldap_filter,
                    ldap_sources.c.attr_username,
                    ldap_sources.c.attr_first_name,
                    ldap_sources.c.attr_last_name,
                    ldap_sources.c.attr_email,
                    ldap_sources.c.is_active,
                    ldap_sources.c.created_at,
                    ldap_sources.c.changed_at,
                ).order_by(ldap_sources.c.name)
            ).all()
        return [_to_ldap_source_out(row) for row in rows]

    @app.get("/v1/ldap/sources/{source_id}", response_model=LDAPSourceOut)
    def get_ldap_source(source_id: int, _: AuthenticatedUser = Depends(authenticate)) -> LDAPSourceOut:
        with engine.connect() as conn:
            row = _load_ldap_source_row(conn, source_id)
        if row is None:
            raise HTTPException(status_code=404, detail="LDAP source not found")
        return _to_ldap_source_out(row)

    @app.post("/v1/ldap/sources/{source_id}/test-connection", response_model=LDAPConnectionTestOut)
    def test_ldap_source_connection(source_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> LDAPConnectionTestOut:
        with engine.connect() as conn:
            row = _load_ldap_source_row(conn, source_id)
        if row is None:
            raise HTTPException(status_code=404, detail="LDAP source not found")

        report = _ldap_test_connection(row, ldap_secret_key=ldap_secret_key)
        if report.ok:
            logger.info("LDAP connection test completed for source %s (%s)", row.name, row.id)
        return report

    @app.post("/v1/ldap/sources/{source_id}/test-user", response_model=LDAPUserTestOut)
    def test_ldap_source_user(
        source_id: int,
        payload: LDAPUserTestIn,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> LDAPUserTestOut:
        with engine.connect() as conn:
            row = _load_ldap_source_row(conn, source_id)
            if row is None:
                raise HTTPException(status_code=404, detail="LDAP source not found")
            report = _ldap_test_user(conn, row, payload.username, payload.password, ldap_secret_key=ldap_secret_key)

        if report.ok:
            logger.info("LDAP user test completed for source %s (%s) and username %s", row.name, row.id, report.username)
        return report

    @app.post("/v1/ldap/sources", response_model=LDAPSourceOut, status_code=status.HTTP_201_CREATED)
    def create_ldap_source(payload: LDAPSourceCreate, _: AuthenticatedUser = Depends(require_write_access)) -> LDAPSourceOut:
        values = payload.model_dump()
        values["name"] = values["name"].strip()
        values["hostname"] = values["hostname"].strip()
        values["base_dn"] = values["base_dn"].strip()
        values["protocol"] = str(values["protocol"]).lower()
        values["server_type"] = str(values["server_type"]).lower()
        values["group_membership"] = str(values["group_membership"]).lower()

        if values["protocol"] not in {"ldap", "ldaps"}:
            raise HTTPException(status_code=400, detail="protocol must be ldap or ldaps")
        if values["server_type"] not in {"ad", "openldap"}:
            raise HTTPException(status_code=400, detail="server_type must be ad or openldap")
        if values["group_membership"] not in {"ad", "memberof"}:
            raise HTTPException(status_code=400, detail="group_membership must be ad or memberof")
        if not (1 <= int(values["port"]) <= 65535):
            raise HTTPException(status_code=400, detail="port must be in 1..65535")

        bind_password = values.pop("bind_password", None)
        if bind_password is not None and not bind_password:
            bind_password = None
        encrypted_bind_password = _encrypt_ldap_bind_password(bind_password, secret_value=ldap_secret_key)

        with engine.begin() as conn:
            existing = conn.execute(
                select(ldap_sources.c.id).where(ldap_sources.c.name == values["name"])
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="LDAP source already exists")

            insert_values = {**values, "bind_password": encrypted_bind_password}
            conn.execute(ldap_sources.insert().values(**insert_values))
            row = conn.execute(
                select(
                    ldap_sources.c.id,
                    ldap_sources.c.name,
                    ldap_sources.c.hostname,
                    ldap_sources.c.port,
                    ldap_sources.c.protocol,
                    ldap_sources.c.verify_certs,
                    ldap_sources.c.server_type,
                    ldap_sources.c.bind_dn,
                    ldap_sources.c.bind_password,
                    ldap_sources.c.base_dn,
                    ldap_sources.c.group_base_dn,
                    ldap_sources.c.group_membership,
                    ldap_sources.c.ldap_filter,
                    ldap_sources.c.attr_username,
                    ldap_sources.c.attr_first_name,
                    ldap_sources.c.attr_last_name,
                    ldap_sources.c.attr_email,
                    ldap_sources.c.is_active,
                    ldap_sources.c.created_at,
                    ldap_sources.c.changed_at,
                ).where(ldap_sources.c.name == values["name"])
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "ldap_source",
                row.name,
                "create",
                {
                    "hostname": row.hostname,
                    "port": row.port,
                    "protocol": row.protocol,
                    "verify_certs": row.verify_certs,
                    "server_type": row.server_type,
                    "is_active": row.is_active,
                },
            )
        return _to_ldap_source_out(row)

    @app.patch("/v1/ldap/sources/{source_id}", response_model=LDAPSourceOut)
    def update_ldap_source(source_id: int, payload: LDAPSourceUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> LDAPSourceOut:
        updates = payload.model_dump(exclude_unset=True)
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        for key in (
            "name",
            "hostname",
            "base_dn",
            "group_base_dn",
            "bind_dn",
            "attr_username",
            "attr_first_name",
            "attr_last_name",
            "attr_email",
        ):
            if key in updates and updates[key] is not None:
                updates[key] = str(updates[key]).strip()

        if "protocol" in updates and updates["protocol"] is not None:
            updates["protocol"] = str(updates["protocol"]).lower()
            if updates["protocol"] not in {"ldap", "ldaps"}:
                raise HTTPException(status_code=400, detail="protocol must be ldap or ldaps")
        if "server_type" in updates and updates["server_type"] is not None:
            updates["server_type"] = str(updates["server_type"]).lower()
            if updates["server_type"] not in {"ad", "openldap"}:
                raise HTTPException(status_code=400, detail="server_type must be ad or openldap")
        if "group_membership" in updates and updates["group_membership"] is not None:
            updates["group_membership"] = str(updates["group_membership"]).lower()
            if updates["group_membership"] not in {"ad", "memberof"}:
                raise HTTPException(status_code=400, detail="group_membership must be ad or memberof")
        if "port" in updates and updates["port"] is not None and not (1 <= int(updates["port"]) <= 65535):
            raise HTTPException(status_code=400, detail="port must be in 1..65535")

        if "bind_password" in updates:
            raw_bind_password = updates["bind_password"]
            if raw_bind_password is None:
                updates["bind_password"] = None
            elif str(raw_bind_password).strip() == "":
                updates.pop("bind_password")
            else:
                updates["bind_password"] = _encrypt_ldap_bind_password(str(raw_bind_password), secret_value=ldap_secret_key)

        updates["changed_at"] = func.now()

        with engine.begin() as conn:
            try:
                result = conn.execute(
                    ldap_sources.update().where(ldap_sources.c.id == source_id).values(**updates)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="LDAP source already exists") from exc

            if result.rowcount == 0:
                raise HTTPException(status_code=404, detail="LDAP source not found")

            row = conn.execute(
                select(
                    ldap_sources.c.id,
                    ldap_sources.c.name,
                    ldap_sources.c.hostname,
                    ldap_sources.c.port,
                    ldap_sources.c.protocol,
                    ldap_sources.c.verify_certs,
                    ldap_sources.c.server_type,
                    ldap_sources.c.bind_dn,
                    ldap_sources.c.bind_password,
                    ldap_sources.c.base_dn,
                    ldap_sources.c.group_base_dn,
                    ldap_sources.c.group_membership,
                    ldap_sources.c.ldap_filter,
                    ldap_sources.c.attr_username,
                    ldap_sources.c.attr_first_name,
                    ldap_sources.c.attr_last_name,
                    ldap_sources.c.attr_email,
                    ldap_sources.c.is_active,
                    ldap_sources.c.created_at,
                    ldap_sources.c.changed_at,
                ).where(ldap_sources.c.id == source_id)
            ).one()

            log_audit_entry(
                conn,
                _.username,
                "ldap_source",
                row.name,
                "update",
                {
                    "hostname": row.hostname,
                    "port": row.port,
                    "protocol": row.protocol,
                    "verify_certs": row.verify_certs,
                    "is_active": row.is_active,
                    "bind_password_changed": "bind_password" in updates,
                },
            )
        return _to_ldap_source_out(row)

    @app.delete("/v1/ldap/sources/{source_id}", response_model=MessageResponse)
    def delete_ldap_source(source_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(ldap_sources.c.id, ldap_sources.c.name).where(ldap_sources.c.id == source_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="LDAP source not found")

            conn.execute(ldap_sources.delete().where(ldap_sources.c.id == source_id))
            log_audit_entry(conn, _.username, "ldap_source", row.name, "delete")
        return MessageResponse(status="ok", message="LDAP source deleted")

    @app.get("/v1/ldap/users", response_model=list[LDAPUserAccessOut])
    def list_ldap_users(_: AuthenticatedUser = Depends(authenticate)) -> list[LDAPUserAccessOut]:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    ldap_user_access.c.id,
                    ldap_user_access.c.username,
                    ldap_user_access.c.source_id,
                    ldap_sources.c.name.label("source_name"),
                    ldap_user_access.c.readonly,
                    ldap_user_access.c.is_active,
                    ldap_user_access.c.last_login_at,
                    ldap_user_access.c.created_at,
                    ldap_user_access.c.changed_at,
                )
                .select_from(ldap_user_access.outerjoin(ldap_sources, ldap_sources.c.id == ldap_user_access.c.source_id))
                .order_by(ldap_user_access.c.username)
            ).all()
        return [LDAPUserAccessOut(**row._mapping) for row in rows]

    @app.patch("/v1/ldap/users/{username}", response_model=LDAPUserAccessOut)
    def update_ldap_user_access(username: str, payload: LDAPUserAccessUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> LDAPUserAccessOut:
        normalized_username = normalize_apiuser_username(username)
        updates = payload.model_dump(exclude_unset=True)
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")
        updates["changed_at"] = func.now()

        with engine.begin() as conn:
            result = conn.execute(
                ldap_user_access.update()
                .where(ldap_user_access.c.username == normalized_username)
                .values(**updates)
            )
            if result.rowcount == 0:
                raise HTTPException(status_code=404, detail="LDAP user policy not found")

            row = conn.execute(
                select(
                    ldap_user_access.c.id,
                    ldap_user_access.c.username,
                    ldap_user_access.c.source_id,
                    ldap_sources.c.name.label("source_name"),
                    ldap_user_access.c.readonly,
                    ldap_user_access.c.is_active,
                    ldap_user_access.c.last_login_at,
                    ldap_user_access.c.created_at,
                    ldap_user_access.c.changed_at,
                )
                .select_from(ldap_user_access.outerjoin(ldap_sources, ldap_sources.c.id == ldap_user_access.c.source_id))
                .where(ldap_user_access.c.username == normalized_username)
            ).one()

            log_audit_entry(
                conn,
                _.username,
                "ldap_user_access",
                normalized_username,
                "update",
                {
                    "readonly": row.readonly,
                    "is_active": row.is_active,
                },
            )
        return LDAPUserAccessOut(**row._mapping)

    @app.delete("/v1/ldap/users/{username}", response_model=MessageResponse)
    def delete_ldap_user_access(username: str, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        normalized_username = normalize_apiuser_username(username)
        with engine.begin() as conn:
            row = conn.execute(
                select(ldap_user_access.c.id, ldap_user_access.c.username)
                .where(ldap_user_access.c.username == normalized_username)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="LDAP user policy not found")
            conn.execute(ldap_user_access.delete().where(ldap_user_access.c.id == row.id))
            log_audit_entry(conn, _.username, "ldap_user_access", normalized_username, "delete")
        return MessageResponse(status="ok", message="LDAP user policy deleted")

    @app.get("/v1/ldap/group-mappings", response_model=list[LDAPGroupRoleMappingOut])
    def list_ldap_group_mappings(source_id: int | None = None, _: AuthenticatedUser = Depends(authenticate)) -> list[LDAPGroupRoleMappingOut]:
        with engine.connect() as conn:
            stmt = (
                select(
                    ldap_group_role_mappings.c.id,
                    ldap_group_role_mappings.c.source_id,
                    ldap_sources.c.name.label("source_name"),
                    ldap_group_role_mappings.c.group_name,
                    ldap_group_role_mappings.c.readonly,
                    ldap_group_role_mappings.c.is_active,
                    ldap_group_role_mappings.c.created_at,
                    ldap_group_role_mappings.c.changed_at,
                )
                .select_from(
                    ldap_group_role_mappings.join(
                        ldap_sources,
                        ldap_sources.c.id == ldap_group_role_mappings.c.source_id,
                    )
                )
                .order_by(ldap_sources.c.name, ldap_group_role_mappings.c.group_name)
            )
            if source_id is not None:
                stmt = stmt.where(ldap_group_role_mappings.c.source_id == source_id)
            rows = conn.execute(stmt).all()
        return [LDAPGroupRoleMappingOut(**row._mapping) for row in rows]

    @app.post("/v1/ldap/group-mappings", response_model=LDAPGroupRoleMappingOut, status_code=status.HTTP_201_CREATED)
    def create_ldap_group_mapping(payload: LDAPGroupRoleMappingCreate, _: AuthenticatedUser = Depends(require_write_access)) -> LDAPGroupRoleMappingOut:
        group_name = payload.group_name.strip().lower()
        if not group_name:
            raise HTTPException(status_code=400, detail="group_name must not be empty")

        with engine.begin() as conn:
            source_exists = conn.execute(
                select(ldap_sources.c.id).where(ldap_sources.c.id == payload.source_id)
            ).scalar_one_or_none()
            if source_exists is None:
                raise HTTPException(status_code=404, detail="LDAP source not found")

            existing = conn.execute(
                select(ldap_group_role_mappings.c.id).where(
                    and_(
                        ldap_group_role_mappings.c.source_id == payload.source_id,
                        ldap_group_role_mappings.c.group_name == group_name,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="Group mapping already exists for this source")

            conn.execute(
                ldap_group_role_mappings.insert().values(
                    source_id=payload.source_id,
                    group_name=group_name,
                    readonly=payload.readonly,
                    is_active=payload.is_active,
                )
            )
            row = conn.execute(
                select(
                    ldap_group_role_mappings.c.id,
                    ldap_group_role_mappings.c.source_id,
                    ldap_sources.c.name.label("source_name"),
                    ldap_group_role_mappings.c.group_name,
                    ldap_group_role_mappings.c.readonly,
                    ldap_group_role_mappings.c.is_active,
                    ldap_group_role_mappings.c.created_at,
                    ldap_group_role_mappings.c.changed_at,
                )
                .select_from(
                    ldap_group_role_mappings.join(
                        ldap_sources,
                        ldap_sources.c.id == ldap_group_role_mappings.c.source_id,
                    )
                )
                .where(
                    and_(
                        ldap_group_role_mappings.c.source_id == payload.source_id,
                        ldap_group_role_mappings.c.group_name == group_name,
                    )
                )
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "ldap_group_mapping",
                f"{row.source_name}:{row.group_name}",
                "create",
                {
                    "readonly": row.readonly,
                    "is_active": row.is_active,
                },
            )
        return LDAPGroupRoleMappingOut(**row._mapping)

    @app.patch("/v1/ldap/group-mappings/{mapping_id}", response_model=LDAPGroupRoleMappingOut)
    def update_ldap_group_mapping(mapping_id: int, payload: LDAPGroupRoleMappingUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> LDAPGroupRoleMappingOut:
        updates = payload.model_dump(exclude_unset=True)
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        if "group_name" in updates and updates["group_name"] is not None:
            updates["group_name"] = str(updates["group_name"]).strip().lower()
            if not updates["group_name"]:
                raise HTTPException(status_code=400, detail="group_name must not be empty")

        with engine.begin() as conn:
            current = conn.execute(
                select(
                    ldap_group_role_mappings.c.id,
                    ldap_group_role_mappings.c.source_id,
                    ldap_group_role_mappings.c.group_name,
                ).where(ldap_group_role_mappings.c.id == mapping_id)
            ).one_or_none()
            if current is None:
                raise HTTPException(status_code=404, detail="LDAP group mapping not found")

            target_source_id = int(updates.get("source_id", current.source_id))
            target_group_name = str(updates.get("group_name", current.group_name))

            source_exists = conn.execute(
                select(ldap_sources.c.id).where(ldap_sources.c.id == target_source_id)
            ).scalar_one_or_none()
            if source_exists is None:
                raise HTTPException(status_code=404, detail="LDAP source not found")

            duplicate = conn.execute(
                select(ldap_group_role_mappings.c.id).where(
                    and_(
                        ldap_group_role_mappings.c.source_id == target_source_id,
                        ldap_group_role_mappings.c.group_name == target_group_name,
                        ldap_group_role_mappings.c.id != mapping_id,
                    )
                )
            ).scalar_one_or_none()
            if duplicate is not None:
                raise HTTPException(status_code=409, detail="Group mapping already exists for this source")

            updates["changed_at"] = func.now()
            conn.execute(
                ldap_group_role_mappings.update().where(ldap_group_role_mappings.c.id == mapping_id).values(**updates)
            )

            row = conn.execute(
                select(
                    ldap_group_role_mappings.c.id,
                    ldap_group_role_mappings.c.source_id,
                    ldap_sources.c.name.label("source_name"),
                    ldap_group_role_mappings.c.group_name,
                    ldap_group_role_mappings.c.readonly,
                    ldap_group_role_mappings.c.is_active,
                    ldap_group_role_mappings.c.created_at,
                    ldap_group_role_mappings.c.changed_at,
                )
                .select_from(
                    ldap_group_role_mappings.join(
                        ldap_sources,
                        ldap_sources.c.id == ldap_group_role_mappings.c.source_id,
                    )
                )
                .where(ldap_group_role_mappings.c.id == mapping_id)
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "ldap_group_mapping",
                f"{row.source_name}:{row.group_name}",
                "update",
                {
                    "readonly": row.readonly,
                    "is_active": row.is_active,
                },
            )
        return LDAPGroupRoleMappingOut(**row._mapping)

    @app.delete("/v1/ldap/group-mappings/{mapping_id}", response_model=MessageResponse)
    def delete_ldap_group_mapping(mapping_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(
                    ldap_group_role_mappings.c.id,
                    ldap_group_role_mappings.c.group_name,
                    ldap_sources.c.name.label("source_name"),
                )
                .select_from(
                    ldap_group_role_mappings.join(
                        ldap_sources,
                        ldap_sources.c.id == ldap_group_role_mappings.c.source_id,
                    )
                )
                .where(ldap_group_role_mappings.c.id == mapping_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="LDAP group mapping not found")
            conn.execute(ldap_group_role_mappings.delete().where(ldap_group_role_mappings.c.id == mapping_id))
            log_audit_entry(conn, _.username, "ldap_group_mapping", f"{row.source_name}:{row.group_name}", "delete")
        return MessageResponse(status="ok", message="LDAP group mapping deleted")

    @app.get("/v1/hypervisors", response_model=list[dict[str, Any]])
    def list_hypervisor_clusters(_: AuthenticatedUser = Depends(authenticate)) -> list[dict[str, Any]]:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    hypervisor_clusters.c.id,
                    hypervisor_clusters.c.name,
                    hypervisor_clusters.c.cluster_type,
                    hypervisor_clusters.c.management_hostname,
                    hypervisor_clusters.c.username,
                    hypervisor_clusters.c.attribute_id,
                    hypervisor_clusters.c.verify_ssl,
                    hypervisor_clusters.c.created_at,
                    hypervisor_clusters.c.changed_at,
                ).order_by(hypervisor_clusters.c.name)
            ).all()
        return [
            {
                "id": row.id,
                "name": row.name,
                "cluster_type": row.cluster_type,
                "management_hostname": row.management_hostname,
                "username": row.username,
                "attribute_id": row.attribute_id,
                "verify_ssl": row.verify_ssl,
                "created_at": row.created_at,
                "changed_at": row.changed_at,
            }
            for row in rows
        ]

    @app.get("/v1/hypervisors/{cluster_id}", response_model=dict[str, Any])
    def get_hypervisor_cluster(cluster_id: int, _: AuthenticatedUser = Depends(authenticate)) -> dict[str, Any]:
        with engine.connect() as conn:
            row = conn.execute(
                select(
                    hypervisor_clusters.c.id,
                    hypervisor_clusters.c.name,
                    hypervisor_clusters.c.cluster_type,
                    hypervisor_clusters.c.management_hostname,
                    hypervisor_clusters.c.username,
                    hypervisor_clusters.c.password,
                    hypervisor_clusters.c.attribute_id,
                    hypervisor_clusters.c.verify_ssl,
                    hypervisor_clusters.c.created_at,
                    hypervisor_clusters.c.changed_at,
                ).where(hypervisor_clusters.c.id == cluster_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Hypervisor cluster not found")

            attribute_name = None
            if row.attribute_id is not None:
                attribute_row = conn.execute(select(attributes.c.name).where(attributes.c.id == row.attribute_id)).scalar_one_or_none()
                attribute_name = attribute_row

            filter_rows = [
                {"filter_type": filter_row.filter_type, "key": filter_row.key, "values": aliases_from_db(filter_row.values_json)}
                for filter_row in conn.execute(
                    select(hypervisor_filters.c.filter_type, hypervisor_filters.c.key, hypervisor_filters.c.values_json)
                    .where(hypervisor_filters.c.cluster_id == cluster_id)
                )
            ]

            payload = {
                "id": row.id,
                "name": row.name,
                "cluster_type": row.cluster_type,
                "management_hostname": row.management_hostname,
                "username": row.username,
                "attribute_id": row.attribute_id,
                "attribute_name": attribute_name,
                "verify_ssl": row.verify_ssl,
                "created_at": row.created_at,
                "changed_at": row.changed_at,
            }

        try:
            probe_result = probe_hypervisor_connection(
                cluster_type=payload["cluster_type"],
                hostname=payload["management_hostname"],
                username=payload["username"],
                password=row.password or "",
                verify_ssl=payload["verify_ssl"],
            )
        except HypervisorProbeError:
            probe_result = {"status": "unreachable", "vm_count": 0, "cluster_cpus": 0, "cluster_memory_gb": 0, "vms": []}
        else:
            probe_result["vms"] = apply_hypervisor_vm_filters(probe_result.get("vms") or [], filter_rows)
            probe_result["vm_count"] = len(probe_result["vms"])

        payload["stats"] = probe_result
        return payload

    @app.post("/v1/hypervisors", response_model=dict[str, Any], status_code=status.HTTP_201_CREATED)
    def create_hypervisor_cluster(payload: HypervisorClusterCreate, _: AuthenticatedUser = Depends(require_write_access)) -> dict[str, Any]:
        cluster_name = payload.name.strip()
        cluster_type = payload.cluster_type.strip().lower()
        hostname = payload.management_hostname.strip()
        username = payload.username.strip()
        password = payload.password

        try:
            probe_hypervisor_connection(
                cluster_type=cluster_type,
                hostname=hostname,
                username=username,
                password=password,
                verify_ssl=payload.verify_ssl,
            )
        except HypervisorProbeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        with engine.begin() as conn:
            existing = conn.execute(select(hypervisor_clusters.c.id).where(hypervisor_clusters.c.name == cluster_name)).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"Hypervisor cluster '{cluster_name}' already exists")
            insert_result = conn.execute(
                hypervisor_clusters.insert().values(
                    name=cluster_name,
                    cluster_type=cluster_type,
                    management_hostname=hostname,
                    username=username,
                    password=password,
                    attribute_id=payload.attribute_id or None,
                    verify_ssl=payload.verify_ssl,
                )
            )
            row = conn.execute(
                select(
                    hypervisor_clusters.c.id,
                    hypervisor_clusters.c.name,
                    hypervisor_clusters.c.cluster_type,
                    hypervisor_clusters.c.management_hostname,
                    hypervisor_clusters.c.username,
                    hypervisor_clusters.c.attribute_id,
                    hypervisor_clusters.c.verify_ssl,
                    hypervisor_clusters.c.created_at,
                    hypervisor_clusters.c.changed_at,
                ).where(hypervisor_clusters.c.id == insert_result.inserted_primary_key[0])
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "hypervisor_cluster",
                cluster_name,
                "create",
                {
                    "cluster_type": cluster_type,
                    "management_hostname": hostname,
                    "username": username,
                    "verify_ssl": payload.verify_ssl,
                },
            )

        return {
            "id": row.id,
            "name": row.name,
            "cluster_type": row.cluster_type,
            "management_hostname": row.management_hostname,
            "username": row.username,
            "attribute_id": row.attribute_id,
            "verify_ssl": row.verify_ssl,
            "created_at": row.created_at,
            "changed_at": row.changed_at,
        }

    @app.patch("/v1/hypervisors/{cluster_id}", response_model=dict[str, Any])
    def update_hypervisor_cluster(
        cluster_id: int,
        payload: HypervisorClusterUpdate,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> dict[str, Any]:
        cluster_name = payload.name.strip()
        cluster_type = payload.cluster_type.strip().lower()
        hostname = payload.management_hostname.strip()
        username = payload.username.strip()
        password = payload.password

        with engine.connect() as conn:
            stored = conn.execute(
                select(hypervisor_clusters.c.password).where(hypervisor_clusters.c.id == cluster_id)
            ).one_or_none()
        if stored is None:
            raise HTTPException(status_code=404, detail="Hypervisor cluster not found")
        if not password:
            password = stored.password

        try:
            probe_hypervisor_connection(
                cluster_type=cluster_type,
                hostname=hostname,
                username=username,
                password=password,
                verify_ssl=payload.verify_ssl,
            )
        except HypervisorProbeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        with engine.begin() as conn:
            existing = conn.execute(
                select(hypervisor_clusters.c.id).where(
                    hypervisor_clusters.c.name == cluster_name,
                    hypervisor_clusters.c.id != cluster_id,
                )
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"Hypervisor cluster '{cluster_name}' already exists")
            update_result = conn.execute(
                hypervisor_clusters.update()
                .where(hypervisor_clusters.c.id == cluster_id)
                .values(
                    name=cluster_name,
                    cluster_type=cluster_type,
                    management_hostname=hostname,
                    username=username,
                    password=password,
                    attribute_id=payload.attribute_id or None,
                    verify_ssl=payload.verify_ssl,
                )
            )
            if update_result.rowcount == 0:
                raise HTTPException(status_code=404, detail="Hypervisor cluster not found")
            row = conn.execute(
                select(
                    hypervisor_clusters.c.id,
                    hypervisor_clusters.c.name,
                    hypervisor_clusters.c.cluster_type,
                    hypervisor_clusters.c.management_hostname,
                    hypervisor_clusters.c.username,
                    hypervisor_clusters.c.attribute_id,
                    hypervisor_clusters.c.verify_ssl,
                    hypervisor_clusters.c.created_at,
                    hypervisor_clusters.c.changed_at,
                ).where(hypervisor_clusters.c.id == cluster_id)
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "hypervisor_cluster",
                cluster_name,
                "update",
                {
                    "cluster_type": cluster_type,
                    "management_hostname": hostname,
                    "username": username,
                    "verify_ssl": payload.verify_ssl,
                },
            )

        return {
            "id": row.id,
            "name": row.name,
            "cluster_type": row.cluster_type,
            "management_hostname": row.management_hostname,
            "username": row.username,
            "attribute_id": row.attribute_id,
            "verify_ssl": row.verify_ssl,
            "created_at": row.created_at,
            "changed_at": row.changed_at,
        }

    @app.delete("/v1/hypervisors/{cluster_id}", response_model=MessageResponse)
    def delete_hypervisor_cluster(cluster_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(select(hypervisor_clusters.c.id, hypervisor_clusters.c.name).where(hypervisor_clusters.c.id == cluster_id)).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Hypervisor cluster not found")
            conn.execute(hypervisor_filters.delete().where(hypervisor_filters.c.cluster_id == cluster_id))
            conn.execute(hypervisor_clusters.delete().where(hypervisor_clusters.c.id == cluster_id))
            log_audit_entry(conn, _.username, "hypervisor_cluster", row.name, "delete")
        return MessageResponse(status="ok", message="Hypervisor cluster deleted")

    @app.get("/v1/hypervisors/{cluster_id}/filters", response_model=list[HypervisorFilterOut])
    def list_hypervisor_filters(cluster_id: int, _: AuthenticatedUser = Depends(authenticate)) -> list[HypervisorFilterOut]:
        with engine.connect() as conn:
            cluster_exists = conn.execute(select(hypervisor_clusters.c.id).where(hypervisor_clusters.c.id == cluster_id)).scalar_one_or_none()
            if cluster_exists is None:
                raise HTTPException(status_code=404, detail="Hypervisor cluster not found")
            rows = conn.execute(
                select(
                    hypervisor_filters.c.id,
                    hypervisor_filters.c.cluster_id,
                    hypervisor_filters.c.filter_type,
                    hypervisor_filters.c.key,
                    hypervisor_filters.c.values_json,
                    hypervisor_filters.c.created_at,
                    hypervisor_filters.c.changed_at,
                ).where(hypervisor_filters.c.cluster_id == cluster_id).order_by(hypervisor_filters.c.id)
            ).all()
        return [to_hypervisor_filter_out(row) for row in rows]

    @app.post("/v1/hypervisors/{cluster_id}/filters", response_model=HypervisorFilterOut, status_code=status.HTTP_201_CREATED)
    def create_hypervisor_filter(cluster_id: int, payload: HypervisorFilterCreate, _: AuthenticatedUser = Depends(require_write_access)) -> HypervisorFilterOut:
        with engine.begin() as conn:
            cluster_exists = conn.execute(select(hypervisor_clusters.c.id).where(hypervisor_clusters.c.id == cluster_id)).scalar_one_or_none()
            if cluster_exists is None:
                raise HTTPException(status_code=404, detail="Hypervisor cluster not found")

            key = payload.key.strip()
            insert_result = conn.execute(
                hypervisor_filters.insert().values(
                    cluster_id=cluster_id,
                    filter_type=payload.filter_type,
                    key=key,
                    values_json=aliases_to_db(payload.values),
                )
            )
            filter_id = insert_result.inserted_primary_key[0]
            row = conn.execute(
                select(
                    hypervisor_filters.c.id,
                    hypervisor_filters.c.cluster_id,
                    hypervisor_filters.c.filter_type,
                    hypervisor_filters.c.key,
                    hypervisor_filters.c.values_json,
                    hypervisor_filters.c.created_at,
                    hypervisor_filters.c.changed_at,
                ).where(hypervisor_filters.c.id == filter_id)
            ).one()
            log_audit_entry(
                conn, _.username, "hypervisor_filter", f"{cluster_id}:{key}", "create",
                {"filter_type": payload.filter_type, "key": key, "values": payload.values},
            )
        return to_hypervisor_filter_out(row)

    @app.delete("/v1/hypervisors/{cluster_id}/filters/{filter_id}", response_model=MessageResponse)
    def delete_hypervisor_filter(cluster_id: int, filter_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(hypervisor_filters.c.id, hypervisor_filters.c.key)
                .where(hypervisor_filters.c.id == filter_id, hypervisor_filters.c.cluster_id == cluster_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Hypervisor filter not found")
            conn.execute(hypervisor_filters.delete().where(hypervisor_filters.c.id == filter_id))
            log_audit_entry(conn, _.username, "hypervisor_filter", f"{cluster_id}:{row.key}", "delete")
        return MessageResponse(status="ok", message="Hypervisor filter deleted")

    @app.get("/v1/datatypes/builtin-validators", response_model=list[str])
    def list_builtin_validators(_: AuthenticatedUser = Depends(authenticate)) -> list[str]:
        return list(BUILTIN_VALIDATORS)

    @app.get("/v1/datatypes", response_model=list[DatatypeOut])
    def list_datatypes(_: AuthenticatedUser = Depends(authenticate)) -> list[DatatypeOut]:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    datatypes.c.id,
                    datatypes.c.name,
                    datatypes.c.description,
                    datatypes.c.regex_pattern,
                    datatypes.c.builtin_validator,
                    datatypes.c.allowed_values,
                    datatypes.c.external_datasource_id,
                    datatypes.c.created_at,
                    datatypes.c.changed_at,
                ).order_by(datatypes.c.name)
            ).all()
        return [to_datatype_out(row) for row in rows]

    @app.post("/v1/datatypes", response_model=DatatypeOut, status_code=status.HTTP_201_CREATED)
    def create_datatype(payload: DatatypeCreate, _: AuthenticatedUser = Depends(require_write_access)) -> DatatypeOut:
        name = payload.name.strip().lower()
        if payload.builtin_validator and payload.builtin_validator not in BUILTIN_VALIDATORS:
            raise HTTPException(status_code=400, detail=f"Invalid builtin_validator '{payload.builtin_validator}'")
        allowed_values = normalize_enum_values(payload.allowed_values or [])
        ensure_single_validation_mode(payload.builtin_validator, payload.regex_pattern, allowed_values, payload.external_datasource_id)
        with engine.begin() as conn:
            existing = conn.execute(
                select(datatypes.c.id).where(datatypes.c.name == name)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"Datatype '{name}' already exists")
            if payload.external_datasource_id is not None:
                datasource_exists = conn.execute(
                    select(external_datasources.c.id).where(external_datasources.c.id == payload.external_datasource_id)
                ).scalar_one_or_none()
                if datasource_exists is None:
                    raise HTTPException(status_code=400, detail="External datasource not found")
            insert_result = conn.execute(
                datatypes.insert().values(
                    name=name,
                    description=payload.description or None,
                    regex_pattern=payload.regex_pattern or None,
                    builtin_validator=payload.builtin_validator or None,
                    allowed_values=aliases_to_db(allowed_values) if allowed_values else None,
                    external_datasource_id=payload.external_datasource_id,
                )
            )
            row = conn.execute(
                select(
                    datatypes.c.id, datatypes.c.name, datatypes.c.description,
                    datatypes.c.regex_pattern, datatypes.c.builtin_validator, datatypes.c.allowed_values,
                    datatypes.c.external_datasource_id,
                    datatypes.c.created_at, datatypes.c.changed_at,
                ).where(datatypes.c.id == insert_result.inserted_primary_key[0])
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "datatype",
                name,
                "create",
                {
                    "description": payload.description or None,
                    "regex_pattern": payload.regex_pattern or None,
                    "builtin_validator": payload.builtin_validator or None,
                    "allowed_values": allowed_values or None,
                    "external_datasource_id": payload.external_datasource_id,
                },
            )
        return to_datatype_out(row)

    @app.patch("/v1/datatypes/{datatype_id}", response_model=DatatypeOut)
    def update_datatype(datatype_id: int, payload: DatatypeUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> DatatypeOut:
        if payload.builtin_validator and payload.builtin_validator not in BUILTIN_VALIDATORS:
            raise HTTPException(status_code=400, detail=f"Invalid builtin_validator '{payload.builtin_validator}'")
        with engine.begin() as conn:
            current = conn.execute(
                select(
                    datatypes.c.name,
                    datatypes.c.regex_pattern,
                    datatypes.c.builtin_validator,
                    datatypes.c.allowed_values,
                    datatypes.c.external_datasource_id,
                ).where(datatypes.c.id == datatype_id)
            ).one_or_none()
            if current is None:
                raise HTTPException(status_code=404, detail="Datatype not found")

            updates: dict[str, Any] = {}
            if payload.name is not None:
                new_name = payload.name.strip().lower()
                if new_name != current.name:
                    existing = conn.execute(
                        select(datatypes.c.id).where(datatypes.c.name == new_name)
                    ).scalar_one_or_none()
                    if existing is not None:
                        raise HTTPException(status_code=409, detail=f"Datatype '{new_name}' already exists")
                    in_use = conn.execute(
                        select(attributes.c.id).where(attributes.c.data_type == current.name).limit(1)
                    ).scalar_one_or_none()
                    if in_use is not None:
                        raise HTTPException(status_code=409, detail="Datatype is in use and cannot be renamed")
                    updates["name"] = new_name
            if payload.description is not None:
                updates["description"] = payload.description or None
            if payload.regex_pattern is not None:
                updates["regex_pattern"] = payload.regex_pattern or None
            if payload.builtin_validator is not None:
                updates["builtin_validator"] = payload.builtin_validator or None
            if payload.allowed_values is not None:
                allowed_values = normalize_enum_values(payload.allowed_values)
                updates["allowed_values"] = aliases_to_db(allowed_values) if allowed_values else None
            if payload.external_datasource_id is not None:
                datasource_exists = conn.execute(
                    select(external_datasources.c.id).where(external_datasources.c.id == payload.external_datasource_id)
                ).scalar_one_or_none()
                if datasource_exists is None:
                    raise HTTPException(status_code=400, detail="External datasource not found")
                updates["external_datasource_id"] = payload.external_datasource_id

            if not updates:
                raise HTTPException(status_code=400, detail="No fields to update")

            effective_builtin_validator = updates.get("builtin_validator", current.builtin_validator)
            effective_regex_pattern = updates.get("regex_pattern", current.regex_pattern)
            effective_allowed_values = (
                normalize_enum_values(payload.allowed_values)
                if payload.allowed_values is not None
                else aliases_from_db(current.allowed_values)
            )
            effective_external_datasource_id = updates.get("external_datasource_id", current.external_datasource_id)
            ensure_single_validation_mode(
                effective_builtin_validator, effective_regex_pattern, effective_allowed_values,
                effective_external_datasource_id,
            )
            # Switching to a different validation mode clears the others, mirroring how the
            # webui's single validation-mode radio button behaves.
            if "builtin_validator" in updates and updates["builtin_validator"]:
                updates.setdefault("allowed_values", None)
                updates.setdefault("external_datasource_id", None)
            if "regex_pattern" in updates and updates["regex_pattern"]:
                updates.setdefault("allowed_values", None)
                updates.setdefault("external_datasource_id", None)
            if updates.get("allowed_values"):
                updates.setdefault("builtin_validator", None)
                updates.setdefault("regex_pattern", None)
                updates.setdefault("external_datasource_id", None)
            if "external_datasource_id" in updates and updates["external_datasource_id"]:
                updates.setdefault("builtin_validator", None)
                updates.setdefault("regex_pattern", None)
                updates.setdefault("allowed_values", None)

            updates["changed_at"] = func.now()
            try:
                conn.execute(
                    datatypes.update().where(datatypes.c.id == datatype_id).values(**updates)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="Datatype name already exists") from exc

            row = conn.execute(
                select(
                    datatypes.c.id, datatypes.c.name, datatypes.c.description,
                    datatypes.c.regex_pattern, datatypes.c.builtin_validator, datatypes.c.allowed_values,
                    datatypes.c.external_datasource_id,
                    datatypes.c.created_at, datatypes.c.changed_at,
                ).where(datatypes.c.id == datatype_id)
            ).one()
            log_audit_entry(conn, _.username, "datatype", row.name, "update", updates)
        return to_datatype_out(row)

    @app.delete("/v1/datatypes/{datatype_id}", response_model=MessageResponse)
    def delete_datatype(datatype_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(datatypes.c.id, datatypes.c.name).where(datatypes.c.id == datatype_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Datatype not found")

            in_use = conn.execute(
                select(attributes.c.id).where(attributes.c.data_type == row.name).limit(1)
            ).scalar_one_or_none()
            if in_use is not None:
                raise HTTPException(status_code=409, detail="Datatype is in use and cannot be deleted")

            try:
                conn.execute(datatypes.delete().where(datatypes.c.id == datatype_id))
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="Datatype is in use and cannot be deleted") from exc
            log_audit_entry(conn, _.username, "datatype", row.name, "delete")

        return MessageResponse(status="ok", message="Datatype deleted")

    def _external_datasource_columns():
        return (
            external_datasources.c.id, external_datasources.c.name, external_datasources.c.source_type,
            external_datasources.c.config_json, external_datasources.c.cache_ttl_seconds,
            external_datasources.c.cached_values_json, external_datasources.c.cached_at,
            external_datasources.c.last_error, external_datasources.c.created_at, external_datasources.c.changed_at,
        )

    @app.get("/v1/external-datasources", response_model=list[ExternalDatasourceOut])
    def list_external_datasources(_: AuthenticatedUser = Depends(authenticate)) -> list[ExternalDatasourceOut]:
        with engine.connect() as conn:
            rows = conn.execute(select(*_external_datasource_columns()).order_by(external_datasources.c.name)).all()
        return [to_external_datasource_out(row) for row in rows]

    @app.get("/v1/external-datasources/{datasource_id}", response_model=ExternalDatasourceOut)
    def get_external_datasource(datasource_id: int, _: AuthenticatedUser = Depends(authenticate)) -> ExternalDatasourceOut:
        with engine.connect() as conn:
            row = conn.execute(
                select(*_external_datasource_columns()).where(external_datasources.c.id == datasource_id)
            ).one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="External datasource not found")
        return to_external_datasource_out(row)

    @app.post("/v1/external-datasources", response_model=ExternalDatasourceOut, status_code=status.HTTP_201_CREATED)
    def create_external_datasource(
        payload: ExternalDatasourceCreate, _: AuthenticatedUser = Depends(require_write_access),
    ) -> ExternalDatasourceOut:
        name = payload.name.strip()
        if payload.source_type == "script" and not allow_external_datasource_scripts:
            raise HTTPException(
                status_code=403,
                detail="Script execution is disabled on this server (set api.allow_external_datasource_scripts: true)",
            )
        config = _external_datasource_config_to_db(payload, existing_config=None, ldap_secret_key=ldap_secret_key)
        with engine.begin() as conn:
            existing = conn.execute(
                select(external_datasources.c.id).where(external_datasources.c.name == name)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"External datasource '{name}' already exists")

            insert_result = conn.execute(
                external_datasources.insert().values(
                    name=name, source_type=payload.source_type, config_json=json.dumps(config),
                    cache_ttl_seconds=payload.cache_ttl_seconds,
                )
            )
            datasource_id = insert_result.inserted_primary_key[0]

            # Best-effort initial fetch so problems surface immediately; never blocks creation.
            values, error = fetch_external_datasource_values(
                conn, payload.source_type, config,
                allow_scripts=allow_external_datasource_scripts, ldap_secret_key=ldap_secret_key,
            )
            conn.execute(
                external_datasources.update().where(external_datasources.c.id == datasource_id).values(
                    cached_values_json=aliases_to_db(values) if values is not None else None,
                    cached_at=func.now() if values is not None else None,
                    last_error=error,
                )
            )
            row = conn.execute(
                select(*_external_datasource_columns()).where(external_datasources.c.id == datasource_id)
            ).one()
            log_audit_entry(conn, _.username, "external_datasource", name, "create", {"source_type": payload.source_type})
        return to_external_datasource_out(row)

    @app.patch("/v1/external-datasources/{datasource_id}", response_model=ExternalDatasourceOut)
    def update_external_datasource(
        datasource_id: int, payload: ExternalDatasourceUpdate, _: AuthenticatedUser = Depends(require_write_access),
    ) -> ExternalDatasourceOut:
        name = payload.name.strip()
        if payload.source_type == "script" and not allow_external_datasource_scripts:
            raise HTTPException(
                status_code=403,
                detail="Script execution is disabled on this server (set api.allow_external_datasource_scripts: true)",
            )
        with engine.begin() as conn:
            current = conn.execute(
                select(external_datasources.c.name, external_datasources.c.config_json)
                .where(external_datasources.c.id == datasource_id)
            ).one_or_none()
            if current is None:
                raise HTTPException(status_code=404, detail="External datasource not found")

            if name != current.name:
                existing = conn.execute(
                    select(external_datasources.c.id).where(external_datasources.c.name == name)
                ).scalar_one_or_none()
                if existing is not None:
                    raise HTTPException(status_code=409, detail=f"External datasource '{name}' already exists")

            existing_config = json.loads(current.config_json)
            config = _external_datasource_config_to_db(payload, existing_config=existing_config, ldap_secret_key=ldap_secret_key)
            try:
                conn.execute(
                    external_datasources.update().where(external_datasources.c.id == datasource_id).values(
                        name=name, source_type=payload.source_type, config_json=json.dumps(config),
                        cache_ttl_seconds=payload.cache_ttl_seconds, changed_at=func.now(),
                    )
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="External datasource name already exists") from exc

            values, error = fetch_external_datasource_values(
                conn, payload.source_type, config,
                allow_scripts=allow_external_datasource_scripts, ldap_secret_key=ldap_secret_key,
            )
            conn.execute(
                external_datasources.update().where(external_datasources.c.id == datasource_id).values(
                    cached_values_json=aliases_to_db(values) if values is not None else None,
                    cached_at=func.now() if values is not None else None,
                    last_error=error,
                )
            )
            row = conn.execute(
                select(*_external_datasource_columns()).where(external_datasources.c.id == datasource_id)
            ).one()
            log_audit_entry(conn, _.username, "external_datasource", name, "update", {"source_type": payload.source_type})
        return to_external_datasource_out(row)

    @app.delete("/v1/external-datasources/{datasource_id}", response_model=MessageResponse)
    def delete_external_datasource(datasource_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(external_datasources.c.id, external_datasources.c.name).where(external_datasources.c.id == datasource_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="External datasource not found")
            in_use = conn.execute(
                select(datatypes.c.id).where(datatypes.c.external_datasource_id == datasource_id).limit(1)
            ).scalar_one_or_none()
            if in_use is not None:
                raise HTTPException(status_code=409, detail="External datasource is in use and cannot be deleted")

            conn.execute(external_datasources.delete().where(external_datasources.c.id == datasource_id))
            log_audit_entry(conn, _.username, "external_datasource", row.name, "delete")
        return MessageResponse(status="ok", message="External datasource deleted")

    @app.post("/v1/external-datasources/{datasource_id}/refresh", response_model=ExternalDatasourceOut)
    def refresh_external_datasource(
        datasource_id: int, _: AuthenticatedUser = Depends(require_write_access),
    ) -> ExternalDatasourceOut:
        with engine.begin() as conn:
            exists_row = conn.execute(
                select(external_datasources.c.id).where(external_datasources.c.id == datasource_id)
            ).scalar_one_or_none()
            if exists_row is None:
                raise HTTPException(status_code=404, detail="External datasource not found")
            get_external_datasource_values(
                conn, datasource_id, allow_scripts=allow_external_datasource_scripts,
                ldap_secret_key=ldap_secret_key, force_refresh=True,
            )
            row = conn.execute(
                select(*_external_datasource_columns()).where(external_datasources.c.id == datasource_id)
            ).one()
        return to_external_datasource_out(row)

    @app.post("/v1/external-datasources/ldap-attributes", response_model=list[str])
    def discover_external_datasource_ldap_attributes(
        payload: ExternalDatasourceLdapAttributesRequest, _: AuthenticatedUser = Depends(require_write_access),
    ) -> list[str]:
        with engine.connect() as conn:
            params = _resolve_ldap_connection_params(
                conn,
                ldap_source_id=payload.ldap_source_id,
                hostname=payload.ldap_hostname,
                port=payload.ldap_port,
                protocol=payload.ldap_protocol,
                verify_certs=payload.ldap_verify_certs,
                bind_dn=payload.ldap_bind_dn,
                bind_password=payload.ldap_bind_password,
                base_dn=payload.ldap_base_dn,
                ldap_filter=payload.ldap_filter,
                ldap_secret_key=ldap_secret_key,
            )
        try:
            return _discover_ldap_attribute_names(params)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Unable to discover LDAP attributes: {exc}") from exc

    @app.get("/v1/operatingsystems", response_model=list[OperatingSystemOut])
    def list_operatingsystems(
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
        _: AuthenticatedUser = Depends(authenticate),
    ) -> list[OperatingSystemOut]:
        stmt = select(
            operatingsystems.c.id,
            operatingsystems.c.name,
            operatingsystems.c.description,
            operatingsystems.c.aliases,
            operatingsystems.c.created_at,
            operatingsystems.c.changed_at,
        )
        if q:
            pattern = f"%{q.strip().lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(operatingsystems.c.name).like(pattern),
                    func.lower(func.coalesce(operatingsystems.c.description, "")).like(pattern),
                    func.lower(func.coalesce(operatingsystems.c.aliases, "")).like(pattern),
                )
            )
        stmt = stmt.order_by(operatingsystems.c.name).limit(limit).offset(offset)

        with engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [to_operatingsystem_out(row) for row in rows]

    @app.post("/v1/operatingsystems", response_model=OperatingSystemOut, status_code=status.HTTP_201_CREATED)
    def create_operatingsystem(payload: OperatingSystemCreate, _: AuthenticatedUser = Depends(require_write_access)) -> OperatingSystemOut:
        name = normalize_operatingsystem_name(payload.name)
        if name == DEFAULT_FETCHMETHOD_OS:
            raise HTTPException(status_code=400, detail=f"Operating system name '{DEFAULT_FETCHMETHOD_OS}' is reserved")
        aliases = normalize_aliases(payload.aliases)
        with engine.begin() as conn:
            existing = conn.execute(
                select(operatingsystems.c.id).where(operatingsystems.c.name == name)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"Operating system '{name}' already exists")

            insert_result = conn.execute(
                operatingsystems.insert().values(
                    name=name,
                    description=payload.description or None,
                    aliases=aliases_to_db(aliases),
                )
            )
            row = conn.execute(
                select(
                    operatingsystems.c.id,
                    operatingsystems.c.name,
                    operatingsystems.c.description,
                    operatingsystems.c.aliases,
                    operatingsystems.c.created_at,
                    operatingsystems.c.changed_at,
                ).where(operatingsystems.c.id == insert_result.inserted_primary_key[0])
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "operatingsystem",
                name,
                "create",
                {
                    "description": payload.description or None,
                    "aliases": aliases,
                },
            )
        return to_operatingsystem_out(row)

    @app.patch("/v1/operatingsystems/{operatingsystem_id}", response_model=OperatingSystemOut)
    def update_operatingsystem(
        operatingsystem_id: int,
        payload: OperatingSystemUpdate,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> OperatingSystemOut:
        updates: dict[str, Any] = {}
        if payload.name is not None:
            normalized_name = normalize_operatingsystem_name(payload.name)
            if normalized_name == DEFAULT_FETCHMETHOD_OS:
                raise HTTPException(status_code=400, detail=f"Operating system name '{DEFAULT_FETCHMETHOD_OS}' is reserved")
            updates["name"] = normalized_name
        if payload.description is not None:
            updates["description"] = payload.description
        if payload.aliases is not None:
            updates["aliases"] = aliases_to_db(payload.aliases)

        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        updates["changed_at"] = func.now()

        with engine.begin() as conn:
            try:
                update_result = conn.execute(
                    operatingsystems.update()
                    .where(operatingsystems.c.id == operatingsystem_id)
                    .values(**updates)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="Operating system name already exists") from exc

            if update_result.rowcount == 0:
                raise HTTPException(status_code=404, detail="Operating system not found")

            row = conn.execute(
                select(
                    operatingsystems.c.id,
                    operatingsystems.c.name,
                    operatingsystems.c.description,
                    operatingsystems.c.aliases,
                    operatingsystems.c.created_at,
                    operatingsystems.c.changed_at,
                ).where(operatingsystems.c.id == operatingsystem_id)
            ).one()
            log_audit_entry(conn, _.username, "operatingsystem", row.name, "update", updates)
        return to_operatingsystem_out(row)

    @app.delete("/v1/operatingsystems/{operatingsystem_id}", response_model=MessageResponse)
    def delete_operatingsystem(operatingsystem_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(operatingsystems.c.id, operatingsystems.c.name).where(operatingsystems.c.id == operatingsystem_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Operating system not found")

            in_use = conn.execute(
                select(attribute_fetchmethod_operatingsystems.c.fetchmethod_id)
                .where(attribute_fetchmethod_operatingsystems.c.operatingsystem_id == operatingsystem_id)
                .limit(1)
            ).scalar_one_or_none()
            if in_use is not None:
                raise HTTPException(status_code=409, detail="Operating system is in use and cannot be deleted")

            conn.execute(operatingsystems.delete().where(operatingsystems.c.id == operatingsystem_id))
            log_audit_entry(conn, _.username, "operatingsystem", row.name, "delete")

        return MessageResponse(status="ok", message="Operating system deleted")

    @app.post("/v1/attributes", response_model=AttributeOut, status_code=status.HTTP_201_CREATED)
    def create_attribute(payload: AttributeCreate, _: AuthenticatedUser = Depends(require_write_access)) -> AttributeOut:
        name = payload.name.strip().lower()
        data_type = payload.data_type.strip().lower()
        with engine.begin() as conn:
            ensure_datatype_exists(conn, data_type)

            existing = conn.execute(
                select(attributes.c.id).where(attributes.c.name == name)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="Attribute already exists")

            insert_result = conn.execute(
                attributes.insert().values(
                    name=name,
                    data_type=data_type,
                    allow_multiple=payload.allow_multiple,
                    immutable=payload.immutable,
                    inventory_group=payload.inventory_group,
                    description=payload.description,
                )
            )
            attribute_id = insert_result.inserted_primary_key[0]
            replace_attribute_fetchmethods(conn, attribute_id, payload.fetchmethods)

            row = conn.execute(
                select(
                    attributes.c.id,
                    attributes.c.name,
                    attributes.c.data_type,
                    attributes.c.allow_multiple,
                    attributes.c.immutable,
                    attributes.c.inventory_group,
                    attributes.c.description,
                    attributes.c.created_at,
                    attributes.c.changed_at,
                ).where(attributes.c.id == attribute_id)
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "attribute",
                name,
                "create",
                {
                    "data_type": data_type,
                    "allow_multiple": payload.allow_multiple,
                    "immutable": payload.immutable,
                    "inventory_group": payload.inventory_group,
                    "description": payload.description,
                    "fetchmethods": [item.model_dump() for item in payload.fetchmethods],
                },
            )

            fetchmethods_by_attribute = fetch_fetchmethods_for_attributes(conn, [attribute_id])
        return to_attribute_out(row, fetchmethods_by_attribute.get(attribute_id, []))

    @app.get("/v1/attributes", response_model=list[AttributeOut])
    def list_attributes(
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
        _: AuthenticatedUser = Depends(authenticate),
    ) -> list[AttributeOut]:
        stmt = select(
            attributes.c.id,
            attributes.c.name,
            attributes.c.data_type,
            attributes.c.allow_multiple,
            attributes.c.immutable,
            attributes.c.inventory_group,
            attributes.c.description,
            attributes.c.created_at,
            attributes.c.changed_at,
        )
        if q:
            pattern = f"%{q.strip().lower()}%"
            fetchmethod_exists = (
                select(attribute_fetchmethods.c.id)
                .where(
                    attribute_fetchmethods.c.attribute_id == attributes.c.id,
                    func.lower(attribute_fetchmethods.c.command).like(pattern),
                )
                .exists()
            )
            stmt = stmt.where(
                or_(
                    func.lower(attributes.c.name).like(pattern),
                    func.lower(func.coalesce(attributes.c.description, "")).like(pattern),
                    fetchmethod_exists,
                )
            )
        stmt = stmt.order_by(attributes.c.name).limit(limit).offset(offset)

        with engine.connect() as conn:
            rows = conn.execute(stmt).all()
            fetchmethods_by_attribute = fetch_fetchmethods_for_attributes(conn, [row.id for row in rows])
        return [to_attribute_out(row, fetchmethods_by_attribute.get(row.id, [])) for row in rows]

    @app.patch("/v1/attributes/{attribute_id}", response_model=AttributeOut)
    def update_attribute(attribute_id: int, payload: AttributeUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> AttributeOut:
        if payload.immutable is not None:
            raise HTTPException(status_code=403, detail="immutable flag cannot be changed via API")

        updates: dict[str, Any] = {}
        if payload.name is not None:
            updates["name"] = payload.name.strip().lower()
        if payload.data_type is not None:
            updates["data_type"] = payload.data_type.strip().lower()
        if payload.description is not None:
            updates["description"] = payload.description
        if payload.allow_multiple is not None:
            updates["allow_multiple"] = payload.allow_multiple
        if payload.inventory_group is not None:
            updates["inventory_group"] = payload.inventory_group

        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        updates["changed_at"] = func.now()

        with engine.begin() as conn:
            immutable_row = conn.execute(
                select(attributes.c.name, attributes.c.immutable).where(attributes.c.id == attribute_id)
            ).one_or_none()
            if immutable_row is None:
                raise HTTPException(status_code=404, detail="Attribute not found")
            if immutable_row.immutable:
                raise HTTPException(status_code=403, detail=f"Attribute '{immutable_row.name}' is immutable and cannot be changed")

            if "data_type" in updates:
                ensure_datatype_exists(conn, updates["data_type"])

            try:
                update_result = conn.execute(
                    attributes.update()
                    .where(attributes.c.id == attribute_id)
                    .values(**updates)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="Attribute name already exists") from exc

            if update_result.rowcount == 0:
                raise HTTPException(status_code=404, detail="Attribute not found")

            row = conn.execute(
                select(
                        attributes.c.id,
                        attributes.c.name,
                        attributes.c.data_type,
                        attributes.c.allow_multiple,
                        attributes.c.immutable,
                        attributes.c.inventory_group,
                        attributes.c.description,
                        attributes.c.created_at,
                        attributes.c.changed_at,
                    ).where(attributes.c.id == attribute_id)
            ).one()

            if payload.fetchmethods is not None:
                replace_attribute_fetchmethods(conn, attribute_id, payload.fetchmethods)

            log_audit_entry(
                conn,
                _.username,
                "attribute",
                row.name,
                "update",
                {
                    **updates,
                    **(
                        {"fetchmethods": [item.model_dump() for item in payload.fetchmethods]}
                        if payload.fetchmethods is not None
                        else {}
                    ),
                },
            )
            fetchmethods_by_attribute = fetch_fetchmethods_for_attributes(conn, [attribute_id])
        return to_attribute_out(row, fetchmethods_by_attribute.get(attribute_id, []))

    @app.delete("/v1/attributes/{attribute_id}", response_model=MessageResponse)
    def delete_attribute(attribute_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        with engine.begin() as conn:
            row = conn.execute(
                select(attributes.c.id, attributes.c.name, attributes.c.immutable).where(attributes.c.id == attribute_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Attribute not found")

            if row.immutable:
                raise HTTPException(status_code=403, detail=f"Attribute '{row.name}' is immutable and cannot be deleted")

            in_use = conn.execute(
                select(assignments.c.id).where(assignments.c.attribute_id == attribute_id).limit(1)
            ).scalar_one_or_none()
            if in_use is not None:
                raise HTTPException(status_code=409, detail="Attribute is in use and cannot be deleted")

            conn.execute(agent_attribute_errors.delete().where(agent_attribute_errors.c.attribute_id == attribute_id))
            conn.execute(attributes.delete().where(attributes.c.id == attribute_id))
            log_audit_entry(conn, _.username, "attribute", row.name, "delete")

        return MessageResponse(status="ok", message="Attribute deleted")

    @app.post("/v1/assets", response_model=AssetOut, status_code=status.HTTP_201_CREATED)
    def create_asset(payload: AssetCreate, _: AuthenticatedUser = Depends(require_write_access)) -> AssetOut:
        assetname = normalize_assetname(payload.assetname)
        with engine.begin() as conn:
            # Unlike agent registration, manual creation may never share a name with
            # an existing asset of either origin.
            existing = conn.execute(
                select(assets.c.id).where(assets.c.assetname == assetname).limit(1)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail="Asset assetname already exists")
            try:
                insert_result = conn.execute(
                    assets.insert().values(assetname=assetname, approved=APPROVAL_NOT_PENDING, systempass_hash=None, active=True)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="Asset assetname already exists") from exc

            asset_id = insert_result.inserted_primary_key[0]
            row = conn.execute(
                select(
                    assets.c.id,
                    assets.c.assetname,
                    assets.c.approved,
                    assets.c.active,
                    assets.c.last_checkin_at,
                    assets.c.created_at,
                    assets.c.changed_at,
                ).where(assets.c.id == asset_id)
            ).one()
            log_audit_entry(conn, _.username, "asset", assetname, "create", {"active": True, "approved": APPROVAL_NOT_PENDING})

            out = build_asset_out([row], conn)[0]
        return out

    @app.get("/v1/assets", response_model=list[AssetOut])
    def list_assets(
        filter: str | None = None,
        active: bool | None = None,
        limit: int = 100,
        offset: int = 0,
        _: AuthenticatedUser = Depends(authenticate),
    ) -> list[AssetOut]:
        stmt = build_asset_select(filter, active).order_by(assets.c.assetname).limit(limit).offset(offset)
        with engine.connect() as conn:
            rows = conn.execute(stmt).all()
            return build_asset_out(rows, conn)

    @app.get("/v1/inventory", response_model=dict[str, Any])
    def get_inventory(
        filter: str | None = None,
        active: bool | None = True,
        _: AuthenticatedUser = Depends(authenticate),
    ) -> dict[str, Any]:
        stmt = build_asset_select(filter, active).order_by(assets.c.assetname)
        with engine.connect() as conn:
            rows = conn.execute(stmt).all()
            return build_inventory(rows, conn)

    @app.get("/v1/assets/merge-candidates", response_model=list[AssetMergeCandidateOut])
    def list_asset_merge_candidates(
        mode: Literal["approval", "merge"],
        exclude_asset_id: int | None = None,
        _: AuthenticatedUser = Depends(authenticate),
    ) -> list[AssetMergeCandidateOut]:
        stmt = select(assets.c.id, assets.c.assetname).where(assets.c.active.is_(True))
        if mode == "approval":
            stmt = stmt.where(assets.c.systempass_hash.is_(None))
        if exclude_asset_id is not None:
            stmt = stmt.where(assets.c.id != exclude_asset_id)
        with engine.connect() as conn:
            rows = conn.execute(stmt.order_by(assets.c.assetname)).all()
        return [AssetMergeCandidateOut(**row._mapping) for row in rows]

    @app.get("/v1/assets/{asset_id}", response_model=AssetOut)
    def get_asset(asset_id: int, _: AuthenticatedUser = Depends(authenticate)) -> AssetOut:
        with engine.connect() as conn:
            row = conn.execute(
                select(
                    assets.c.id,
                    assets.c.assetname,
                    assets.c.approved,
                    assets.c.active,
                    assets.c.last_checkin_at,
                    assets.c.created_at,
                    assets.c.changed_at,
                ).where(assets.c.id == asset_id)
            ).one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail="Asset not found")
            return build_asset_out([row], conn)[0]

    @app.patch("/v1/assets/{asset_id}", response_model=AssetOut)
    def update_asset(asset_id: int, payload: AssetUpdate, _: AuthenticatedUser = Depends(require_write_access)) -> AssetOut:
        updates: dict[str, Any] = {}
        if payload.assetname is not None:
            updates["assetname"] = normalize_assetname(payload.assetname)
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        updates["changed_at"] = func.now()

        with engine.begin() as conn:
            if "assetname" in updates:
                # Same rule as manual creation: renaming may never collide with any
                # existing asset of either origin.
                existing = conn.execute(
                    select(assets.c.id).where(
                        assets.c.assetname == updates["assetname"], assets.c.id != asset_id
                    ).limit(1)
                ).scalar_one_or_none()
                if existing is not None:
                    raise HTTPException(status_code=409, detail="Asset assetname already exists")
            try:
                update_result = conn.execute(
                    assets.update()
                    .where(assets.c.id == asset_id)
                    .values(**updates)
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="Asset assetname already exists") from exc

            if update_result.rowcount == 0:
                raise HTTPException(status_code=404, detail="Asset not found")

            row = conn.execute(
                select(
                    assets.c.id,
                    assets.c.assetname,
                    assets.c.approved,
                    assets.c.active,
                    assets.c.last_checkin_at,
                    assets.c.created_at,
                    assets.c.changed_at,
                ).where(assets.c.id == asset_id)
            ).one()
            log_audit_entry(conn, _.username, "asset", row.assetname, "update", updates)
            return build_asset_out([row], conn)[0]

    @app.post("/v1/assets/{asset_id}/approve", response_model=AssetOut)
    def approve_asset(
        asset_id: int,
        payload: AssetApproveRequest | None = None,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> AssetOut:
        request = payload or AssetApproveRequest()
        with engine.begin() as conn:
            asset_ids = {asset_id}
            if request.source_asset_id is not None:
                asset_ids.add(request.source_asset_id)
            asset_rows = get_assets_for_transfer(conn, asset_ids)
            target = asset_rows.get(asset_id)
            if target is None:
                raise HTTPException(status_code=404, detail="Asset not found")
            if not target.active or target.approved != APPROVAL_PENDING or not target.systempass_hash:
                raise HTTPException(status_code=409, detail="Asset is not an active pending agent asset")

            if request.mode == "map_existing":
                source = asset_rows.get(request.source_asset_id)
                if source is None:
                    raise HTTPException(status_code=404, detail="Source asset not found")
                if source.id == target.id:
                    raise HTTPException(status_code=400, detail="Source and target assets must be different")
                if not source.active or source.systempass_hash is not None:
                    raise HTTPException(status_code=409, detail="Source asset must be active and manually created")
                details = transfer_asset_data(conn, source, target)
                log_asset_transfer(conn, _.username, "approval_map", details)

            conn.execute(
                assets.update()
                .where(assets.c.id == asset_id)
                .values(approved=APPROVAL_APPROVED, active=True, changed_at=func.now())
            )

            row = conn.execute(
                select(
                    assets.c.id,
                    assets.c.assetname,
                    assets.c.approved,
                    assets.c.active,
                    assets.c.last_checkin_at,
                    assets.c.created_at,
                    assets.c.changed_at,
                ).where(assets.c.id == asset_id)
            ).one()
            log_audit_entry(
                conn,
                _.username,
                "asset",
                row.assetname,
                "approve",
                {"mode": request.mode, "source_asset_id": request.source_asset_id},
            )
            return build_asset_out([row], conn)[0]

    @app.post("/v1/assets/approve-all", response_model=MessageResponse)
    def approve_all_assets(
        payload: BulkApprovalRequest | None = None,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> MessageResponse:
        with engine.begin() as conn:
            pending_rows = conn.execute(
                select(assets.c.id, assets.c.assetname)
                .where(assets.c.approved == APPROVAL_PENDING, assets.c.active.is_(True))
                .with_for_update()
            ).all()
            pending_ids = {row.id for row in pending_rows}
            if payload is None:
                items = [BulkApprovalItem(pending_asset_id=row.id, action="approve_new") for row in pending_rows]
            else:
                items = payload.items
                item_ids = [item.pending_asset_id for item in items]
                if len(item_ids) != len(set(item_ids)):
                    raise HTTPException(status_code=400, detail="Each pending asset may appear only once")
                if set(item_ids) != pending_ids:
                    raise HTTPException(status_code=409, detail="Bulk review must include every active pending asset")

            source_ids = [item.source_asset_id for item in items if item.source_asset_id is not None]
            if len(source_ids) != len(set(source_ids)):
                raise HTTPException(status_code=400, detail="A manual source asset may be mapped only once")

            all_ids = pending_ids | set(source_ids)
            asset_rows = get_assets_for_transfer(conn, all_ids)
            approved_count = 0
            mapped_count = 0
            pending_count = 0
            for item in items:
                target = asset_rows.get(item.pending_asset_id)
                if target is None or not target.active or target.approved != APPROVAL_PENDING or not target.systempass_hash:
                    raise HTTPException(status_code=409, detail=f"Asset {item.pending_asset_id} is not an active pending agent asset")
                if item.action == "leave_pending":
                    pending_count += 1
                    continue
                if item.action == "map_existing":
                    source = asset_rows.get(item.source_asset_id)
                    if source is None:
                        raise HTTPException(status_code=404, detail=f"Source asset {item.source_asset_id} not found")
                    if source.id == target.id or not source.active or source.systempass_hash is not None:
                        raise HTTPException(status_code=409, detail=f"Source asset {source.id} must be a different active manual asset")
                    details = transfer_asset_data(conn, source, target)
                    log_asset_transfer(conn, _.username, "approval_map", details)
                    mapped_count += 1
                conn.execute(
                    assets.update()
                    .where(assets.c.id == target.id)
                    .values(approved=APPROVAL_APPROVED, active=True, changed_at=func.now())
                )
                approved_count += 1

            log_audit_entry(
                conn,
                _.username,
                "asset",
                "*",
                "approve_all",
                {"approved": approved_count, "mapped": mapped_count, "left_pending": pending_count},
            )
        return MessageResponse(
            status="ok",
            message=f"Approved {approved_count} assets ({mapped_count} mapped); {pending_count} left pending",
        )

    @app.post("/v1/assets/{source_asset_id}/merge", response_model=AssetOut)
    def merge_manual_asset(
        source_asset_id: int,
        payload: AssetMergeRequest,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> AssetOut:
        if source_asset_id == payload.target_asset_id:
            raise HTTPException(status_code=400, detail="Source and target assets must be different")
        with engine.begin() as conn:
            asset_rows = get_assets_for_transfer(conn, {source_asset_id, payload.target_asset_id})
            source = asset_rows.get(source_asset_id)
            target = asset_rows.get(payload.target_asset_id)
            if source is None or target is None:
                raise HTTPException(status_code=404, detail="Source or target asset not found")
            if not source.active or source.systempass_hash is not None:
                raise HTTPException(status_code=409, detail="Source asset must be active and manually created")
            if not target.active:
                raise HTTPException(status_code=409, detail="Target asset must be active")

            details = transfer_asset_data(conn, source, target)
            log_asset_transfer(conn, _.username, "manual_merge", details)
            row = conn.execute(
                select(
                    assets.c.id,
                    assets.c.assetname,
                    assets.c.approved,
                    assets.c.active,
                    assets.c.last_checkin_at,
                    assets.c.created_at,
                    assets.c.changed_at,
                ).where(assets.c.id == target.id)
            ).one()
            return build_asset_out([row], conn)[0]

    @app.post("/v1/agent/register", response_model=AgentRegisterResponse, status_code=status.HTTP_201_CREATED)
    def register_agent(payload: AgentRegisterRequest) -> AgentRegisterResponse:
        with engine.begin() as conn:
            if payload.asset_id is not None:
                row = conn.execute(
                    select(assets.c.id, assets.c.assetname, assets.c.systempass_hash).where(assets.c.id == payload.asset_id)
                ).one_or_none()
                if row is None:
                    raise HTTPException(status_code=404, detail="Asset not found")
                if row.systempass_hash:
                    raise HTTPException(status_code=403, detail="Asset already registered; agent registration denied")
                asset_id = row.id
                assetname = row.assetname
            else:
                if not payload.assetname:
                    raise HTTPException(status_code=400, detail="assetname is required when asset_id is not provided")
                assetname = normalize_assetname(payload.assetname)
                try:
                    insert_result = conn.execute(
                        assets.insert().values(
                            assetname=assetname,
                            approved=APPROVAL_PENDING,
                            systempass_hash=None,
                            is_agent=True,
                            active=True,
                        )
                    )
                except IntegrityError as exc:
                    # uq_assets_assetname_is_agent only blocks same-origin collisions, so
                    # this can only mean another agent already owns this assetname.
                    raise HTTPException(status_code=409, detail="An agent is already registered for this assetname") from exc
                asset_id = insert_result.inserted_primary_key[0]

            systempass = _new_systempass()
            try:
                conn.execute(
                    assets.update()
                    .where(assets.c.id == asset_id)
                    .values(
                        approved=APPROVAL_PENDING,
                        systempass_hash=generate_password_hash(systempass),
                        is_agent=True,
                        changed_at=func.now(),
                    )
                )
            except IntegrityError as exc:
                raise HTTPException(status_code=409, detail="An agent is already registered for this assetname") from exc
            log_audit_entry(conn, "agent-registration", "asset", str(asset_id), "register")
            return AgentRegisterResponse(
                id=asset_id,
                assetname=assetname,
                approved=APPROVAL_PENDING,
                systempass=systempass,
            )

    @app.post("/v1/agent/bootstrap", response_model=AgentBootstrapResponse)
    def agent_bootstrap(payload: AgentAuthRequest) -> AgentBootstrapResponse:
        with engine.connect() as conn:
            row = verify_agent_credentials(conn, payload.asset_id, payload.systempass)
            if not row.active:
                raise HTTPException(status_code=409, detail="Asset is decommissioned")

            if row.approved != APPROVAL_APPROVED:
                return AgentBootstrapResponse(
                    approved=row.approved,
                    asset_id=row.id,
                    assetname=row.assetname,
                    tasks=[],
                )

            if not payload.operating_system:
                raise HTTPException(status_code=400, detail="operating_system is required for approved assets")

            tasks = fetch_agent_tasks(conn, payload.operating_system)
            return AgentBootstrapResponse(
                approved=row.approved,
                asset_id=row.id,
                assetname=row.assetname,
                tasks=tasks,
            )

    @app.post("/v1/agent/report", response_model=AgentReportResponse)
    def agent_report(payload: AgentReportRequest) -> AgentReportResponse:
        with engine.begin() as conn:
            asset_row = verify_agent_credentials(conn, payload.asset_id, payload.systempass)
            if not asset_row.active:
                raise HTTPException(status_code=409, detail="Asset is decommissioned")
            if asset_row.approved != APPROVAL_APPROVED:
                raise HTTPException(status_code=403, detail=f"Asset is not approved (state={asset_row.approved})")

            conn.execute(
                assets.update()
                .where(assets.c.id == asset_row.id)
                .values(last_checkin_at=func.now(), changed_at=assets.c.changed_at)
            )

            updated_count = 0
            unchanged_count = 0
            errors: list[AgentReportError] = []
            for index, item in enumerate(payload.values):
                normalized_name = item.attribute_name.strip().lower()
                attribute_row = conn.execute(
                    select(attributes.c.id, attributes.c.data_type, attributes.c.allow_multiple)
                    .where(attributes.c.name == normalized_name)
                ).one_or_none()
                if attribute_row is None:
                    errors.append(AgentReportError(
                        index=index, attribute_name=normalized_name, reason="Unknown attribute",
                    ))
                    continue

                try:
                    validate_attribute_value(
                        conn, attribute_row.data_type, item.value,
                        allow_scripts=allow_external_datasource_scripts, ldap_secret_key=ldap_secret_key,
                    )
                except HTTPException as exc:
                    if exc.status_code != 400:
                        raise
                    errors.append(AgentReportError(
                        index=index, attribute_name=normalized_name,
                        reason=f"Value does not satisfy data_type '{attribute_row.data_type}'",
                    ))
                    conn.execute(agent_attribute_errors.delete().where(
                        agent_attribute_errors.c.asset_id == asset_row.id,
                        agent_attribute_errors.c.attribute_id == attribute_row.id,
                    ))
                    conn.execute(agent_attribute_errors.insert().values(
                        asset_id=asset_row.id, attribute_id=attribute_row.id,
                        reason=errors[-1].reason,
                    ))
                    continue
                conn.execute(agent_attribute_errors.delete().where(
                    agent_attribute_errors.c.asset_id == asset_row.id,
                    agent_attribute_errors.c.attribute_id == attribute_row.id,
                ))
                if has_same_active_assignment(conn, asset_row.id, attribute_row.id, item.value):
                    unchanged_count += 1
                    continue
                apply_assignment_policy(conn, asset_row.id, attribute_row)
                conn.execute(
                    assignments.insert().values(
                        asset_id=asset_row.id,
                        attribute_id=attribute_row.id,
                        value=item.value,
                        assigned=True,
                    )
                )
                updated_count += 1

            log_audit_entry(
                conn,
                f"agent:{asset_row.id}",
                "asset",
                asset_row.assetname,
                "agent_report",
                {
                    "updated_count": updated_count,
                    "unchanged_count": unchanged_count,
                    "rejected_count": len(errors),
                    "errors": [error.model_dump() for error in errors],
                },
            )
        if errors:
            logger.warning(
                "Agent report for asset %s rejected %s of %s values (attributes: %s)",
                asset_row.id, len(errors), len(payload.values),
                ", ".join(sorted({error.attribute_name for error in errors})),
            )
        return AgentReportResponse(
            status="partial" if errors else "ok",
            message=f"Assignments updated: {updated_count}; unchanged: {unchanged_count}; rejected: {len(errors)}",
            updated_count=updated_count, unchanged_count=unchanged_count,
            rejected_count=len(errors), errors=errors,
        )

    @app.post("/v1/assets/{asset_ref}/attributes", response_model=MessageResponse)
    def add_asset_attribute(asset_ref: str, payload: dict[str, Any], _: AuthenticatedUser = Depends(require_write_access)) -> MessageResponse:
        attribute_id, attribute_name, value = parse_asset_assign_payload(payload)

        with engine.begin() as conn:
            asset_row = resolve_asset_ref(conn, asset_ref)
            if not asset_row.active:
                raise HTTPException(status_code=409, detail="Asset is decommissioned")

            if attribute_id is not None:
                attribute_row = conn.execute(
                    select(attributes.c.id, attributes.c.data_type, attributes.c.allow_multiple).where(attributes.c.id == attribute_id)
                ).one_or_none()
            else:
                attribute_row = conn.execute(
                    select(attributes.c.id, attributes.c.data_type, attributes.c.allow_multiple).where(attributes.c.name == attribute_name)
                ).one_or_none()
            if attribute_row is None:
                raise HTTPException(status_code=404, detail="Attribute not found")

            validate_attribute_value(
                conn, attribute_row.data_type, value,
                allow_scripts=allow_external_datasource_scripts, ldap_secret_key=ldap_secret_key,
            )

            if has_same_active_assignment(conn, asset_row.id, attribute_row.id, value):
                attribute_name_for_log = conn.execute(
                    select(attributes.c.name).where(attributes.c.id == attribute_row.id)
                ).scalar_one()
                log_audit_entry(
                    conn,
                    _.username,
                    "assignment",
                    f"{asset_row.id}:{attribute_name_for_log}",
                    "assign-skip-unchanged",
                    {"asset": asset_ref, "attribute": attribute_name_for_log, "value": value},
                )
                return MessageResponse(status="ok", message="Assignment unchanged")

            apply_assignment_policy(conn, asset_row.id, attribute_row)

            conn.execute(
                assignments.insert().values(
                    asset_id=asset_row.id,
                    attribute_id=attribute_row.id,
                    value=value,
                    assigned=True,
                )
            )
            attribute_name_for_log = conn.execute(
                select(attributes.c.name).where(attributes.c.id == attribute_row.id)
            ).scalar_one()
            log_audit_entry(
                conn,
                _.username,
                "assignment",
                f"{asset_row.id}:{attribute_name_for_log}",
                "assign",
                {"asset": asset_ref, "attribute": attribute_name_for_log, "value": value},
            )

        return MessageResponse(status="ok", message="Attribute assigned to asset")

    @app.delete("/v1/assets/{asset_ref}/attributes/{attribute_ref}", response_model=MessageResponse)
    def remove_asset_attribute(
        asset_ref: str,
        attribute_ref: str,
        value: str | None = None,
        _: AuthenticatedUser = Depends(require_write_access),
    ) -> MessageResponse:
        with engine.begin() as conn:
            asset_row = resolve_asset_ref(conn, asset_ref)
            if not asset_row.active:
                raise HTTPException(status_code=409, detail="Asset is decommissioned")

            attribute_row = resolve_attribute_ref(conn, attribute_ref)

            remove_stmt = assignments.update().where(
                assignments.c.asset_id == asset_row.id,
                assignments.c.attribute_id == attribute_row.id,
                assignments.c.assigned.is_(True),
            )
            if value is not None:
                normalized_value = normalize_assignment_value(value)
                normalized_db_value = func.replace(
                    func.replace(func.coalesce(assignments.c.value, ""), "\r\n", "\n"),
                    "\r",
                    "\n",
                )
                remove_stmt = remove_stmt.where(normalized_db_value == normalized_value)

            removed_rows = conn.execute(remove_stmt.values(assigned=False, changed_at=func.now())).rowcount or 0
            if removed_rows == 0:
                raise HTTPException(status_code=404, detail="Assignment not found")

            conn.execute(
                assignments.insert().values(
                    asset_id=asset_row.id,
                    attribute_id=attribute_row.id,
                    value=value,
                    assigned=False,
                )
            )
            log_audit_entry(
                conn,
                _.username,
                "assignment",
                f"{asset_row.id}:{attribute_row.name}",
                "remove",
                {"asset": asset_ref, "attribute": attribute_row.name, "value": value},
            )

        return MessageResponse(status="ok", message="Attribute removed from asset")

    @app.get("/v1/assets/{asset_ref}/attributes/{attribute_ref}/history", response_model=list[AssignmentHistoryOut])
    def asset_attribute_history(
        asset_ref: str,
        attribute_ref: str,
        _: AuthenticatedUser = Depends(authenticate),
    ) -> list[AssignmentHistoryOut]:
        with engine.connect() as conn:
            asset_row = resolve_asset_ref(conn, asset_ref)
            attribute_row = resolve_attribute_ref(conn, attribute_ref)

            rows = conn.execute(
                select(
                    assignments.c.id,
                    assignments.c.attribute_id,
                    attributes.c.name.label("attribute_name"),
                    assignments.c.value,
                    assignments.c.assigned,
                    assignments.c.assigned_at,
                    assignments.c.changed_at,
                )
                .join(attributes, attributes.c.id == assignments.c.attribute_id)
                .where(
                    assignments.c.asset_id == asset_row.id,
                    assignments.c.attribute_id == attribute_row.id,
                )
                .order_by(assignments.c.assigned_at.desc(), assignments.c.id.desc())
            ).all()

        return [AssignmentHistoryOut(**row._mapping) for row in rows]

    @app.get("/v1/audit", response_model=list[AuditLogOut])
    def list_audit(_: AuthenticatedUser = Depends(authenticate)) -> list[AuditLogOut]:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    audit_log.c.id,
                    audit_log.c.actor_username,
                    audit_log.c.entity_type,
                    audit_log.c.entity_ref,
                    audit_log.c.action,
                    audit_log.c.details,
                    audit_log.c.created_at,
                ).order_by(audit_log.c.created_at.desc(), audit_log.c.id.desc())
            ).all()
        return [AuditLogOut(**row._mapping) for row in rows]

    @app.post("/v1/assets/{asset_id}/decommission", response_model=AssetOut)
    def decommission_asset(asset_id: int, _: AuthenticatedUser = Depends(require_write_access)) -> AssetOut:
        with engine.begin() as conn:
            update_result = conn.execute(
                assets.update()
                .where(assets.c.id == asset_id)
                .values(active=False, changed_at=func.now())
            )
            if update_result.rowcount == 0:
                raise HTTPException(status_code=404, detail="Asset not found")
            row = conn.execute(
                select(
                    assets.c.id,
                    assets.c.assetname,
                    assets.c.approved,
                    assets.c.active,
                    assets.c.last_checkin_at,
                    assets.c.created_at,
                    assets.c.changed_at,
                ).where(assets.c.id == asset_id)
            ).one()
            log_audit_entry(conn, _.username, "asset", row.assetname, "decommission", {"active": False})
            return build_asset_out([row], conn)[0]

    return app


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in {"-h", "--help", "help"}:
        print_top_level_help()
        return

    if len(sys.argv) > 1 and sys.argv[1] == "create-user":
        raise SystemExit(run_create_user_command(sys.argv[2:]))

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    api_cfg = load_api_config(DEFAULT_API_CONFIG)
    host = str(api_cfg.get("host", "127.0.0.1"))
    port = int(api_cfg.get("port", 8080))
    app = create_app(DEFAULT_API_CONFIG)
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
