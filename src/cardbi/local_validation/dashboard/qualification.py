"""Concrete cross-process cached local qualification; not login/P0 readiness."""

from collections.abc import Callable
from dataclasses import fields
from datetime import datetime
from hashlib import sha256
import json
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import _canonical, _digest, _text, _utc
from cardbi.local_validation.control_contracts import local_control_policy_sha256
from cardbi.local_validation.settings import LocalReportReadSettings, LocalSettings
from cardbi.local_validation.storage import AclReader, read_local_acl
from .collection_contracts import HealthBinding, VerifiedBinding
from .qualification_files import (
    NativeQualificationMutex,
    QualificationFiles,
    QualificationUnavailable,
    WriterMutex,
)
from .qualification_validation import QualificationFacts, validate_qualification, _safe_token

_VERSION = "cardbi.dashboard-qualification.v1"
Validator = Callable[[LocalSettings, Engine, Principal, str, AclReader], QualificationFacts]


def _domain(value: str) -> str:
    _text(value, 255)
    if value != value.strip():
        raise QualificationUnavailable()
    return sha256(
        b"cardbi.dashboard-qualification-domain.v1\0" + value.casefold().encode()
    ).hexdigest()


def _binding_fields(binding: HealthBinding) -> dict[str, Any]:
    return {f.name: getattr(binding, f.name) for f in fields(binding)}


def _binding_hash(domain: str, nonce: str, binding: HealthBinding) -> str:
    values = _binding_fields(binding)
    values.pop("binding_sha256")
    return sha256(
        _canonical(("cardbi.dashboard-qualified-binding.v1", domain, nonce, values))
    ).hexdigest()


def _encode(domain: str, nonce: str, proof: VerifiedBinding | None) -> bytes:
    return _canonical(
        {
            "version": _VERSION,
            "domain_sha256": domain,
            "nonce": nonce,
            "qualified": proof is not None,
            "verified_at": None
            if proof is None
            else proof.verified_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "binding": None if proof is None else _binding_fields(proof.binding),
        }
    )


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise QualificationUnavailable()
        result[key] = value
    return result


def _decode(raw: bytes, domain: str) -> VerifiedBinding | None:
    obj = json.loads(raw, object_pairs_hook=_pairs)
    if type(obj) is not dict or set(obj) != {
        "version",
        "domain_sha256",
        "nonce",
        "qualified",
        "verified_at",
        "binding",
    }:
        raise QualificationUnavailable()
    if (
        obj["version"] != _VERSION
        or obj["domain_sha256"] != domain
        or type(obj["qualified"]) is not bool
    ):
        raise QualificationUnavailable()
    _digest(obj["nonce"])
    proof = None
    if obj["qualified"]:
        binding = obj["binding"]
        if type(binding) is not dict or set(binding) != {f.name for f in fields(HealthBinding)}:
            raise QualificationUnavailable()
        if type(binding["institution_ids"]) is not list:
            raise QualificationUnavailable()
        binding["institution_ids"] = tuple(binding["institution_ids"])
        actual = HealthBinding(**binding)
        _safe_token(actual.worker_ref)
        _safe_token(actual.binding_generation)
        proof = VerifiedBinding(actual, datetime.fromisoformat(obj["verified_at"]))
        if actual.binding_sha256 != _binding_hash(domain, obj["nonce"], actual):
            raise QualificationUnavailable()
    elif obj["verified_at"] is not None or obj["binding"] is not None:
        raise QualificationUnavailable()
    if raw != _encode(domain, obj["nonce"], proof):
        raise QualificationUnavailable()
    return proof


class DashboardQualificationReader:
    """Web capability: fixed qualification metadata only. Constructor is inert."""

    def __init__(
        self,
        read_settings: LocalReportReadSettings,
        data_domain: str,
        *,
        acl_reader: AclReader = read_local_acl,
    ) -> None:
        self.settings = read_settings
        self._domain_value = data_domain
        self._acl = acl_reader

    def current(self) -> VerifiedBinding | None:
        try:
            if type(self.settings) is not LocalReportReadSettings:
                return None
            self.settings.__post_init__()
            domain = _domain(self._domain_value)
            return _decode(QualificationFiles(self.settings.storage_root, self._acl).read(), domain)
        except Exception:
            return None


class DashboardQualificationWriter:
    """Worker capability. Explicit qualify is the sole expensive validation entry.

    Validator/mutex injection is trusted composition for synthetic tests, never
    an HTTP or caller-provided qualification credential. Defaults are concrete.
    """

    def __init__(
        self,
        settings: LocalSettings,
        engine: Engine,
        actor: Principal,
        worker_ref: str,
        *,
        data_domain: str,
        acl_reader: AclReader = read_local_acl,
        validator: Validator = validate_qualification,
        mutex_factory: Callable[..., WriterMutex] = NativeQualificationMutex,
    ) -> None:
        self._settings, self._engine, self._actor, self._worker = (
            settings,
            engine,
            actor,
            worker_ref,
        )
        self._domain_value, self._acl = data_domain, acl_reader
        self._validator, self._mutex_factory = validator, mutex_factory
        self._proof: VerifiedBinding | None = None
        self._facts: QualificationFacts | None = None
        self._identity: tuple[object, ...] | None = None

    def _reader(self) -> DashboardQualificationReader:
        return DashboardQualificationReader(
            LocalReportReadSettings(
                self._settings.storage_root,
                self._settings.storage_root / "reports",
                self._settings.policy,
            ),
            self._domain_value,
            acl_reader=self._acl,
        )

    def current(self) -> VerifiedBinding | None:
        try:
            if self._proof is None or self._facts is None or self._facts.current() is not True:
                self._proof, self._facts = None, None
                return None
            raw, identity = QualificationFiles(self._settings.storage_root, self._acl).snapshot()
            if (
                identity != self._identity
                or _decode(raw, _domain(self._domain_value)) != self._proof
            ):
                self._proof, self._facts = None, None
                return None
            if self._facts.current() is not True:
                self._proof, self._facts = None, None
                return None
            return self._proof
        except Exception:
            self._proof, self._facts = None, None
            return None

    def qualify(self, now: datetime) -> VerifiedBinding:
        self._proof, self._facts = None, None
        mutex: WriterMutex | None = None
        owned = False
        files: QualificationFiles | None = None
        invalidation: bytes | None = None
        committed = False
        try:
            _utc(now)
            if type(self._settings) is not LocalSettings or type(self._actor) is not Principal:
                raise QualificationUnavailable()
            self._settings.__post_init__()
            self._actor.__post_init__()
            if (
                self._actor.role is not ApplicationRole.ADMINISTRATOR
                or not set(self._actor.institution_ids)
                <= set(self._settings.policy.institution_ids)
                or not self._actor.institution_ids
            ):
                raise QualificationUnavailable()
            _safe_token(self._worker)
            domain, nonce = _domain(self._domain_value), uuid4().hex + uuid4().hex
            mutex = self._mutex_factory(self._settings.storage_root)
            if not mutex.acquire():
                raise QualificationUnavailable()
            owned = True
            files = QualificationFiles(self._settings.storage_root, self._acl)
            invalidation = _encode(domain, nonce, None)
            files.write(invalidation)  # durable generation invalidation BEFORE any preflight/SQL
            facts = self._validator(
                self._settings, self._engine, self._actor, self._worker, self._acl
            )
            if type(facts) is not QualificationFacts:
                raise QualificationUnavailable()
            facts.validate()
            binding = HealthBinding(
                self._worker,
                facts.binding_generation,
                "0" * 64,
                facts.schema_sha256,
                facts.grants_sha256,
                self._settings.executable_sha256,
                self._settings.capability_profile_sha256,
                local_control_policy_sha256(self._settings.policy),
                tuple(sorted(self._actor.institution_ids)),
            )
            from dataclasses import replace

            proof = VerifiedBinding(
                replace(binding, binding_sha256=_binding_hash(domain, nonce, binding)), now
            )
            facts.validate()
            files.write(_encode(domain, nonce, proof))
            raw, identity = files.snapshot()
            if _decode(raw, domain) != proof or facts.current() is not True:
                raise QualificationUnavailable()
            self._facts, self._proof = facts, proof
            self._identity = identity
            committed = True
        except Exception:
            self._facts, self._proof = None, None
            if owned and files is not None and invalidation is not None:
                try:
                    files.write(invalidation)
                except Exception:
                    pass  # Never repair permissions or expose native exceptions.
        finally:
            if owned and mutex is not None:
                try:
                    mutex.release()
                except Exception:
                    committed = False
                    self._facts, self._proof = None, None
        if not committed or self._proof is None:
            raise QualificationUnavailable() from None
        return self._proof
