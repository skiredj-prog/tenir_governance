"""Deployment manifest schema and artifact verification tests."""

import hashlib
import json

import pytest

import tenir_governance
import tenir_kernel
from tenir_governance import deployment_safety
from tenir_kernel.deployment_manifest import verify_deployment_manifest
from tenir_governance.deployment_safety import (
    MULTI_HOST_DISABLED_MESSAGE,
    RAFT_PRODUCTION_DISABLED_MESSAGE,
    enforce_host_scope,
    require_production_manifest,
)


def _write_valid_manifest(directory):
    artifact = directory / "service.bin"
    artifact.write_bytes(b"reviewed deployment artifact")
    manifest = {
        "manifest_version": "1",
        "deployment_id": "test-deployment",
        "release": {"package": "tenir-governance", "version": tenir_governance.__version__},
        "runtime_contract": {"engine_spec_version": "TENIR-2.0", "schema_version": "1.2"},
        "deployment": {"environment": "test", "host_scope": "single-host"},
        "mode": "ENFORCE",
        "governance_controls": {"i2_payload_binding": True, "i5_conflict_hold": True},
        "budget_store": {"backend": "sqlite_wal", "database": "state/consensus.sqlite3"},
        "raft": {
            "enabled": False,
            "peer_authentication": False,
            "serialization": "not_used",
            "production_allowed": False,
        },
        "artifacts": [{
            "path": "service.bin",
            "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        }],
    }
    path = directory / "deployment.manifest"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path, manifest


def test_verifier_accepts_manifest_and_checks_artifact_digest(tmp_path):
    path, _manifest = _write_valid_manifest(tmp_path)

    result = verify_deployment_manifest(path)

    assert result["valid"] is True
    assert result["release_version"] == tenir_governance.__version__
    assert result["artifact_count"] == 1


def test_verifier_rejects_artifact_digest_mismatch(tmp_path):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["artifacts"][0]["sha256"] = "0" * 64
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_deployment_manifest(path)


def test_verifier_accepts_raft_outside_production(tmp_path):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["raft"] = {
        "enabled": True, "peer_authentication": True, "serialization": "json", "production_allowed": False,
    }
    path.write_text(json.dumps(manifest), encoding="utf-8")

    assert verify_deployment_manifest(path)["raft_enabled"] is True


@pytest.mark.parametrize("raft", [
    {"enabled": True, "peer_authentication": False, "serialization": "json", "production_allowed": False},
    {"enabled": True, "peer_authentication": True, "serialization": "pickle", "production_allowed": False},
    {"enabled": True, "peer_authentication": True, "serialization": "json", "production_allowed": True},
])
def test_verifier_rejects_unsecured_raft_manifest(tmp_path, raft):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["raft"] = raft
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="invalid deployment manifest"):
        verify_deployment_manifest(path)


def test_verifier_rejects_missing_required_governance_controls(tmp_path):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["governance_controls"]["i2_payload_binding"] = False
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="invalid deployment manifest"):
        verify_deployment_manifest(path)


# No version number closes FM-20: neither the release that was planned to do it,
# nor a later one, nor one that cannot be read.
ANY_VERSION = ["5.7.6", "5.8.0-dev.0", "5.8.0", "5.8.1", "5.10.0", "6.0.0", "60.1.2+local"]


@pytest.mark.parametrize("release_version", ANY_VERSION)
def test_verifier_rejects_a_multi_host_manifest_of_any_release(tmp_path, release_version):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["release"]["version"] = release_version
    manifest["deployment"]["host_scope"] = "multi-host"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="Multi-host is disabled while FM-20 is open"):
        verify_deployment_manifest(path)


@pytest.mark.parametrize("release_version", ANY_VERSION)
def test_verifier_rejects_raft_in_production_in_any_release(tmp_path, release_version):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["release"]["version"] = release_version
    manifest["deployment"]["environment"] = "production"
    manifest["raft"] = {
        "enabled": True,
        "peer_authentication": True,
        "serialization": "json",
        "production_allowed": False,
    }
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="FM-20 is open"):
        verify_deployment_manifest(path)


@pytest.mark.parametrize("release_version", [*ANY_VERSION, "5.8", "main", "v5.8.0"])
@pytest.mark.parametrize("variable", ["HOST_SCOPE", "TENIR_HOST_SCOPE"])
def test_no_release_number_opens_the_multi_host_scope(release_version, variable):
    with pytest.raises(RuntimeError, match="Multi-host is disabled while FM-20 is open"):
        enforce_host_scope({variable: "multi-host"}, release_version=release_version)


def test_fm20_is_open():
    """Closing FM-20 is a decision on reviewed evidence: it has to change this test."""
    assert deployment_safety.FM20_CLOSURE is None


CLOSURE = {
    "first_release": "5.9.0",
    "transport_review": "review.md at 0123abc",
    "authentication_review": "review.md at 0123abc",
    "multi_host_campaign_review": "campaign.md at 0123abc",
    "owner_decision": "decision.md at 0123abc",
}


@pytest.mark.parametrize("missing", list(CLOSURE))
@pytest.mark.parametrize("value", [None, "", "  ", True])
def test_fm20_cannot_be_closed_without_every_record(missing, value):
    with pytest.raises(ValueError, match=missing):
        deployment_safety.FM20Closure(**{**CLOSURE, missing: value})


def test_fm20_closure_opens_only_the_releases_that_contain_it(monkeypatch):
    monkeypatch.setattr(deployment_safety, "FM20_CLOSURE", deployment_safety.FM20Closure(**CLOSURE))
    environ = {"HOST_SCOPE": "multi-host"}
    for contained in ("5.9.0", "5.9.0+local", "5.9.1", "5.10.0-dev.0", "6.0.0"):
        assert enforce_host_scope(environ, release_version=contained) == "multi-host"
    for earlier in ("5.7.7", "5.8.0", "5.8.12", "5.9.0-dev.3", "5.9.0-rc.1", "5.9", "main"):
        with pytest.raises(RuntimeError, match="FM-20 is open"):
            enforce_host_scope(environ, release_version=earlier)


def test_conflicting_host_scope_aliases_fail_closed():
    with pytest.raises(RuntimeError, match="HOST_SCOPE and TENIR_HOST_SCOPE conflict"):
        enforce_host_scope({
            "HOST_SCOPE": "single-host",
            "TENIR_HOST_SCOPE": "multi-host",
        }, release_version="5.7.6")


def test_conflicting_environment_aliases_fail_closed():
    from tenir_governance.deployment_safety import runtime_environment

    with pytest.raises(RuntimeError, match="TENIR_ENV and ENVIRONMENT conflict"):
        runtime_environment({"TENIR_ENV": "development", "ENVIRONMENT": "production"})


def test_kernel_and_governance_release_versions_match():
    assert tenir_kernel.__version__ == tenir_governance.__version__ == "5.8.0-dev.0"


def test_api_startup_refuses_multi_host_scope(monkeypatch):
    from tenir_kernel.api import create_app

    monkeypatch.setenv("HOST_SCOPE", "multi-host")
    monkeypatch.delenv("TENIR_DEPLOYMENT_MANIFEST", raising=False)

    with pytest.raises(RuntimeError, match="Multi-host is disabled while FM-20 is open"):
        create_app()


def test_cli_serve_refuses_multi_host_scope(monkeypatch):
    from tenir_kernel.cli import main

    monkeypatch.setenv("HOST_SCOPE", "multi-host")
    monkeypatch.delenv("TENIR_DEPLOYMENT_MANIFEST", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        main(["serve"])

    assert exc_info.value.code == 2


def test_api_production_startup_requires_manifest(monkeypatch):
    from tenir_kernel.api import create_app

    monkeypatch.setenv("TENIR_ENV", "production")
    monkeypatch.setenv("HOST_SCOPE", "single-host")
    monkeypatch.delenv("TENIR_DEPLOYMENT_MANIFEST", raising=False)

    with pytest.raises(RuntimeError, match="TENIR_DEPLOYMENT_MANIFEST is required"):
        create_app()


def test_raft_backend_refuses_production_startup(monkeypatch):
    from tenir_governance.operations.raft_backend import RaftConsensusBackend

    monkeypatch.setenv("TENIR_ENV", "production")
    monkeypatch.setenv("HOST_SCOPE", "single-host")

    with pytest.raises(RuntimeError, match="FM-20 is open"):
        RaftConsensusBackend("127.0.0.1:7000", [])


def test_production_startup_requires_a_matching_manifest(tmp_path):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["deployment"]["environment"] = "production"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    environ = {
        "TENIR_ENV": "production",
        "HOST_SCOPE": "single-host",
        "TENIR_DEPLOYMENT_MANIFEST": str(path),
    }

    verified = require_production_manifest(environ, verify_deployment_manifest)

    assert verified["environment"] == "production"
    assert verified["host_scope"] == "single-host"
    assert verified["raft_enabled"] is False
    assert verified["raft_production_allowed"] is False


def test_production_startup_fails_closed_without_manifest():
    with pytest.raises(RuntimeError, match="TENIR_DEPLOYMENT_MANIFEST is required"):
        require_production_manifest({"TENIR_ENV": "production"}, verify_deployment_manifest)


def test_production_startup_rejects_manifest_for_another_release(tmp_path):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["deployment"]["environment"] = "production"
    manifest["release"]["version"] = "5.7.0"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    environ = {
        "TENIR_ENV": "production",
        "HOST_SCOPE": "single-host",
        "TENIR_DEPLOYMENT_MANIFEST": str(path),
    }

    with pytest.raises(RuntimeError, match="does not match installed package"):
        require_production_manifest(environ, verify_deployment_manifest)


def test_raft_error_remains_specific_to_fm20():
    assert "FM-20" in MULTI_HOST_DISABLED_MESSAGE
    assert "FM-20" in RAFT_PRODUCTION_DISABLED_MESSAGE


@pytest.mark.parametrize("relative_path", ["../outside.bin", "nested/../../outside.bin"])
def test_verifier_rejects_artifact_path_escape(tmp_path, relative_path):
    path, manifest = _write_valid_manifest(tmp_path)
    manifest["artifacts"][0]["path"] = relative_path
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="must stay within"):
        verify_deployment_manifest(path)
