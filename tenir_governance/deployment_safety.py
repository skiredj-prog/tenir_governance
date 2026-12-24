"""Fail-closed deployment policy: production, host scope and the Raft backend."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, fields
from importlib.metadata import PackageNotFoundError, version
from typing import Mapping


MULTI_HOST_DISABLED_MESSAGE = (
    "Multi-host is disabled while FM-20 is open (Raft transport between hosts). "
    "No release number lifts this, only the recorded closure of FM-20. See Threat Model."
)
RAFT_PRODUCTION_DISABLED_MESSAGE = (
    "Raft is not allowed in production while FM-20 is open "
    "(Raft transport between hosts). See Threat Model."
)
_ENVIRONMENTS = {"development", "test", "staging", "production"}
_HOST_SCOPES = {"single-host", "multi-host"}
_RELEASE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?")


@dataclass(frozen=True)
class FM20Closure:
    """The reviewed records that close FM-20 (docs/ROADMAP_90_DAYS.md, gate 3).

    Every record names a document and the commit it was obtained on. They are
    all required: a correction that is implemented, or demonstrated but not
    reviewed, does not close FM-20.
    """

    first_release: str              # first version that contains what was reviewed
    transport_review: str           # independent review of the replacement transport
    authentication_review: str      # independent review of peer identity and key rotation
    multi_host_campaign_review: str  # campaign on distinct hosts, independently reviewed
    owner_decision: str             # explicit decision of the release owner

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"FM-20 cannot be closed without {field.name}")
        if not _RELEASE.fullmatch(self.first_release):
            raise ValueError("first_release must be a release version")


# FM-20 is open. The replacement transport of the 5.8 line is implemented, but
# none of these records exists. Only a reviewed change of this constant opens
# the guards below; the version number of a release never does.
FM20_CLOSURE: FM20Closure | None = None


def fm20_open(release_version: str) -> bool:
    """True unless FM-20 is closed, on record, in this release or an earlier one."""
    if FM20_CLOSURE is None:
        return True
    release = _RELEASE.fullmatch(release_version)
    if release is None:
        return True
    first = _RELEASE.fullmatch(FM20_CLOSURE.first_release)
    number, first_number = (tuple(map(int, match.group(1, 2, 3))) for match in (release, first))
    if number != first_number:
        return number < first_number
    # A pre-release comes before its release: 5.9.0-dev.1 is not yet 5.9.0.
    return release.group(4) is not None and release.group(4) != first.group(4)


def current_release_version() -> str:
    """Return the source package version, falling back closed to this candidate."""
    try:
        from tenir_governance import __version__

        return str(__version__)
    except (ImportError, AttributeError):
        try:
            return version("tenir-governance")
        except PackageNotFoundError:
            return "5.8.0-dev.0"


def runtime_environment(environ: Mapping[str, str] | None = None) -> str:
    values = os.environ if environ is None else environ
    primary = values.get("TENIR_ENV")
    alias = values.get("ENVIRONMENT")
    if primary is not None and alias is not None:
        if primary.strip().lower() != alias.strip().lower():
            raise RuntimeError("TENIR_ENV and ENVIRONMENT conflict")
    environment = (primary if primary is not None else alias or "development")
    environment = environment.strip().lower()
    if environment not in _ENVIRONMENTS:
        raise RuntimeError(
            "TENIR_ENV must be development, test, staging, or production"
        )
    return environment


def enforce_host_scope(
    environ: Mapping[str, str] | None = None,
    *,
    release_version: str | None = None,
) -> str:
    """Reject unsupported host scopes before an API or consensus node starts."""
    values = os.environ if environ is None else environ
    primary = values.get("HOST_SCOPE")
    alias = values.get("TENIR_HOST_SCOPE")
    if primary is not None and alias is not None:
        normalized_primary = primary.strip().lower().replace("_", "-")
        normalized_alias = alias.strip().lower().replace("_", "-")
        if normalized_primary != normalized_alias:
            raise RuntimeError("HOST_SCOPE and TENIR_HOST_SCOPE conflict")
    scope = (primary if primary is not None else alias or "single-host")
    scope = scope.strip().lower().replace("_", "-")
    if scope not in _HOST_SCOPES:
        raise RuntimeError("HOST_SCOPE must be single-host or multi-host")

    running_version = release_version or current_release_version()
    if fm20_open(running_version) and scope == "multi-host":
        raise RuntimeError(MULTI_HOST_DISABLED_MESSAGE)
    return scope


def require_production_manifest(
    environ: Mapping[str, str] | None,
    verify_manifest,
) -> dict | None:
    """Require and cross-check the manifest whenever production mode is selected."""
    values = os.environ if environ is None else environ
    environment = runtime_environment(values)
    scope = enforce_host_scope(values)
    manifest_path = values.get("TENIR_DEPLOYMENT_MANIFEST")

    if environment == "production" and not manifest_path:
        raise RuntimeError(
            "TENIR_DEPLOYMENT_MANIFEST is required when TENIR_ENV=production"
        )
    if not manifest_path:
        return None

    result = verify_manifest(manifest_path)
    if result.get("release_version") != current_release_version():
        raise RuntimeError("deployment manifest release version does not match installed package")
    if result.get("environment") != environment:
        raise RuntimeError("deployment manifest environment does not match TENIR_ENV")
    if result.get("host_scope") != scope:
        raise RuntimeError("deployment manifest host_scope does not match HOST_SCOPE")
    if environment == "production":
        if result.get("raft_enabled") is not False:
            raise RuntimeError(RAFT_PRODUCTION_DISABLED_MESSAGE)
        if result.get("raft_production_allowed") is not False:
            raise RuntimeError(RAFT_PRODUCTION_DISABLED_MESSAGE)
    return result
