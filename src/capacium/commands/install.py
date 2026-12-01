import os
import json as _json
import re
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, List, Tuple
from datetime import datetime
from ..storage import StorageManager
from ..registry import Registry
from ..versioning import VersionManager
from ..fingerprint import compute_fingerprint, compute_bundle_fingerprint, evidence_exclude_patterns
from ..trust import IngestOutcome
from ..manifest import Manifest, ManifestDeclarationError
from ..models import Capability, ConflictResult, ConflictState, Kind
from ..kinds import KIND_EXAMPLES, CapaciumKind
from ..runtimes import (
    RuntimeResolver,
    format_failure_report,
    infer_required_runtimes,
    prompt_and_resolve_runtimes,
)
from ..framework_detector import resolve_frameworks, create_framework_symlinks, detect_active_frameworks
from ..adapters.mcp_config_patcher import RuntimeUnavailableError
from ..utils.copytree import remove_git_metadata, ensure_execution_permissions
from ._journal import (
    _make_journal_path, _write_journal, _delete_journal,
    _serialize_cap, _encode_file_content, _encode_bytes, recover_orphaned_journals,
)
from ..utils.fs import rmtree as fs_rmtree

_GITHUB_SHORT_RE = re.compile(r"^([\w.-]+/[\w.-]+)$")
_CANONICAL_ID_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SOURCE_PROVENANCE_FILE = ".capacium-source.json"


class _InstallJournal:
    """Operation journal for transactional install (CAP117-TRANSACT-004).

    Records the immutable plan and every write surface before mutation.
    On failure, restores pre-install state. On success, commits the journal.

    The journal is persisted to disk (~/.capacium/journal/) before the first
    mutation, so orphan recovery after a crash or signal can roll back
    incomplete operations.
    """

    def __init__(self, cap_id: str, version: str):
        self.cap_id = cap_id
        self.version = version
        self._plan: dict = {}
        self._files: dict = {}        # Path -> bytes | None (absent before)
        self._links: dict = {}        # Path -> target str | None (absent before)
        self._new_paths: list = []    # Paths created (dirs/files) for rollback removal
        self._prior_cap: Optional[Capability] = None  # Capability row replaced by upsert
        self._adapter_statuses: list = []  # (cap_id, version, framework) set
        self._json_output: bool = False
        self._resolved_frameworks: list = []
        self._journal_path: Optional[Path] = None

    # ── plan ───────────────────────────────────────────────────────────
    def set_plan(self, **kwargs) -> None:
        """Record the immutable operation plan before the first mutation."""
        self._plan = {
            "operation": "install",
            "cap_id": self.cap_id,
            "version": self.version,
            "timestamp": datetime.now().isoformat(),
            **kwargs,
        }

    # ── durable persistence ────────────────────────────────────────────
    def persist(self) -> Path:
        """Write the journal to disk before the first mutation.

        Returns the journal file path. Must be called after set_plan()
        and snapshot_adapter_surfaces() but before any mutation.
        """
        self._journal_path = _make_journal_path(
            self.cap_id, self.version, "install"
        )
        data = {
            "cap_id": self.cap_id,
            "version": self.version,
            "plan": self._plan,
            "files": {
                str(k): _encode_file_content(k) for k in self._files
            },
            "links": {str(k): v for k, v in self._links.items()},
            "new_paths": [str(p) for p in self._new_paths],
            "prior_cap": _serialize_cap(self._prior_cap),
            "committed": False,
        }
        _write_journal(self._journal_path, data)
        return self._journal_path

    def _flush(self) -> None:
        """Re-persist the journal after a mutation so the durable record
        always contains the complete set of operations performed so far.

        This is the append-only contract: every record_* call that
        happens after the initial persist() is immediately written to
        disk with fsync, so a SIGKILL at any mutation boundary leaves a
        journal that describes the actual state on disk for recovery.
        """
        if self._journal_path is not None:
            _write_journal(self._journal_path, self._to_disk_data())

    def _to_disk_data(self) -> dict:
        """Build a complete serializable snapshot for the durable journal.

        Uses the in-memory snapshot bytes so that flush-after-mutation
        re-serializes the pre-mutation content, not whatever is on disk
        after the mutation already ran.
        """
        return {
            "cap_id": self.cap_id,
            "version": self.version,
            "plan": self._plan,
            "files": {
                str(k): _encode_bytes(v) for k, v in self._files.items()
            },
            "links": {str(k): v for k, v in self._links.items()},
            "new_paths": [str(p) for p in self._new_paths],
            "prior_cap": _serialize_cap(self._prior_cap),
            "committed": False,
        }

    # ── recording ──────────────────────────────────────────────────────
    def record_file(self, path: Path) -> None:
        """Snapshot a file before it gets modified."""
        path = Path(path)
        if path in self._files:
            return
        try:
            self._files[path] = path.read_bytes() if path.is_file() else None
        except OSError:
            self._files[path] = None

    def record_link(self, path: Path) -> None:
        """Snapshot a symlink before it gets created or modified."""
        path = Path(path)
        if path in self._links:
            return
        if path.is_symlink():
            self._links[path] = os.readlink(path)
        else:
            self._links[path] = None

    def set_prior_cap(self, cap: Optional[Capability]) -> None:
        """Record the pre-existing registry row so upsert can be reversed."""
        self._prior_cap = cap

    def record_adapter_status(self, cap_id: str, version: str, framework: str) -> None:
        """Record an adapter status that was set during this install."""
        self._adapter_statuses.append((cap_id, version, framework))

    def record_new_path(self, path: Path) -> None:
        """Record a path created during install so it can be removed on rollback."""
        self._new_paths.append(Path(path))

    def snapshot_adapter_surfaces(
        self, cap_name: str, frameworks: list, registry
    ) -> None:
        """Record all write surfaces the install may touch before any mutation."""
        from ..adapters import get_adapter
        from ..framework_detector import harness_link_roots

        # Only snapshot config files for frameworks this install actually
        # targets.  Foreign harness configs (and their secrets) must never
        # enter the transaction journal (CAP117-TRANSACT-004 criterion 6).
        for fw_name in set(frameworks):
            try:
                adapter = get_adapter(fw_name)
            except Exception:
                continue
            config_path = getattr(adapter, "config_path", None)
            if config_path is not None:
                self.record_file(Path(config_path))

        for location in harness_link_roots().values():
            parent_dir = Path(location)
            for link_path in (
                parent_dir / cap_name,
                parent_dir / f"{cap_name}.md",
            ):
                self.record_link(link_path)
            if parent_dir.is_dir():
                for item in parent_dir.iterdir():
                    if item.is_dir() and not item.is_symlink():
                        for link_path in (
                            item / cap_name,
                            item / f"{cap_name}.md",
                        ):
                            self.record_link(link_path)

    # ── outcome ────────────────────────────────────────────────────────
    def restore(self) -> None:
        """Roll back every mutation to the pre-install state."""
        registry = Registry()

        # 1. Restore or remove the registry row.
        try:
            if self._prior_cap is not None:
                registry.upsert_capability(self._prior_cap)
            else:
                registry.remove_capability(self.cap_id, self.version)
        except Exception:
            pass

        # 2. Restore adapter config files.
        for path, content in self._files.items():
            try:
                if content is None:
                    if path.is_file():
                        path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
            except OSError:
                pass

        # 3. Restore symlinks.
        for path, target in self._links.items():
            try:
                if path.is_symlink():
                    path.unlink()
                if target is not None:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.symlink_to(target)
            except OSError:
                pass

        # 4. Remove newly created paths (package dirs, etc.) in reverse order.
        for path in reversed(self._new_paths):
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    path.unlink()
            except OSError:
                pass

        # 4b. Remove empty parent directories left by the rollback.
        from ._journal import _remove_empty_parents
        _remove_empty_parents([str(p) for p in self._new_paths])

    def commit(self) -> None:
        """Mark the transaction committed — delete the durable journal."""
        if self._journal_path is not None:
            _delete_journal(self._journal_path)
            self._journal_path = None


def _install_disposition(existing_before, fingerprint: str):
    """Classify a fresh install against whatever already occupies its slot.

    The one place an install observes an ingest condition and asks for its
    disposition, so the order of a re-install is deterministic:
    unchanged bytes -> DUPLICATE, changed bytes -> CONFLICT, nothing there ->
    ACCEPTED.
    """
    from ..trust import classify_ingest, IngestCondition

    incoming = "sha256:" + fingerprint
    if existing_before is None:
        return classify_ingest(IngestCondition.DECISION_RESERVED)

    existing = "sha256:" + existing_before.fingerprint
    if existing == incoming:
        return classify_ingest(IngestCondition.DUPLICATE, incoming_digest=incoming)
    return classify_ingest(
        IngestCondition.CONFLICT,
        existing_digest=existing,
        incoming_digest=incoming,
    )


@dataclass(frozen=True)
class SourceProvenance:
    source_url: str
    source_ref: str
    source_commit: str
    version: str


@dataclass(frozen=True)
class RemoteTag:
    tag: str
    version: str
    source_ref: str
    source_commit: str


def _write_source_provenance(repo_dir: Path, provenance: SourceProvenance) -> None:
    (repo_dir / _SOURCE_PROVENANCE_FILE).write_text(
        _json.dumps(
            {
                "source_url": provenance.source_url,
                "source_ref": provenance.source_ref,
                "source_commit": provenance.source_commit,
                "version": provenance.version,
            },
            indent=2,
        )
        + "\n"
    )


def _read_source_provenance(repo_dir: Path) -> Optional[SourceProvenance]:
    path = repo_dir / _SOURCE_PROVENANCE_FILE
    if not path.exists():
        return None
    try:
        data = _json.loads(path.read_text())
        return SourceProvenance(
            source_url=str(data["source_url"]),
            source_ref=str(data["source_ref"]),
            source_commit=str(data["source_commit"]),
            version=str(data["version"]),
        )
    except (KeyError, TypeError, ValueError, _json.JSONDecodeError, OSError):
        return None


def install_capability(
    cap_spec: str,
    source_dir: Optional[Path] = None,
    no_lock: bool = False,
    skip_runtime_check: bool = False,
    all_frameworks: bool = False,
    offline: bool = False,
    framework: Optional[str] = None,
    force: bool = False,
    from_tarball: Optional[str] = None,
    yes: bool = False,
    github_token: Optional[str] = None,
    registry_url: Optional[str] = None,
    project: Optional[str] = None,
    prune: bool = False,
    json_output: bool = False,
) -> bool:
    # Recover any orphaned journals before starting a new mutation.
    recover_orphaned_journals()

    local_source_manifest = None
    if source_dir is not None:
        source_raw = str(source_dir)
        source_path = Path(source_raw)
        is_remote_reference = _is_remote_source_reference(source_raw)
        if not is_remote_reference:
            # Validate a caller-supplied local source before StorageManager or
            # Registry can create operator-home state. Remote sources retain
            # their Exchange declaration precedence and clone-time migration.
            try:
                local_source_manifest = Manifest.detect_source_declaration(
                    source_path
                )
            except ManifestDeclarationError as exc:
                if json_output:
                    print(_json.dumps({
                        "operation": "install",
                        "cap_id": cap_spec,
                        "status": "error",
                        "error": str(exc),
                    }))
                else:
                    print(f"Error: {exc}")
                raise

    if project:
        # V7/STAB-006: explicit project root for project-scoped clients
        # (cursor). Without it, those adapters never write into cwd.
        from ..utils.project_scope import set_project_root
        set_project_root(project)

    if skip_runtime_check:
        # Propagate the explicit bypass to the adapter-level runtime gate
        # (McpConfigPatcher.validate_entry_runtimes) and any child processes.
        os.environ["CAPACIUM_SKIP_RUNTIME_CHECK"] = "1"

    # BUG-009: Auto-detect capability name from tarball manifest
    autodetected_name = None
    if from_tarball is not None and (not cap_spec or cap_spec.strip() == ""):
        autodetected_name = _detect_name_from_tarball(from_tarball)
        if autodetected_name is None:
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_spec": cap_spec or "",
                    "status": "error",
                    "error": "could not auto-detect capability name from tarball",
                }))
            else:
                print("Error: could not auto-detect capability name from tarball.")
                print("  Specify the capability name: cap install --from-tarball <file.tar.gz> <name>")
            return False
        cap_spec = autodetected_name

    if local_source_manifest is not None and (
        not cap_spec or cap_spec.strip() == ""
    ):
        if local_source_manifest.name:
            cap_spec = (
                f"{local_source_manifest.owner}/{local_source_manifest.name}"
                if local_source_manifest.owner
                else local_source_manifest.name
            )

    spec = VersionManager.parse_version_spec(cap_spec)
    owner = spec["owner"]
    cap_name = spec["skill"]
    version_spec = spec["version"]

    # V13b/STAB-001: 3-part IDs (owner/repo/skill or owner/repo::skill)
    # install only the sub-skill subtree of a multi-skill repository — never
    # the full repo copy that broke the owner/name/version layout.
    sub_skill_repo = None
    if "::" in cap_name:
        sub_skill_repo, sub_name = cap_name.split("::", 1)
        cap_name = sub_name.strip()
    elif "/" in cap_name:
        sub_skill_repo, sub_name = cap_name.split("/", 1)
        cap_name = sub_name.strip().strip("/").split("/")[-1]

    # P6-004/security: a user-supplied capability or owner name must never
    # escape the package store (``cap install ..`` and friends). Validate
    # before any StorageManager/Registry creates operator-home state. An empty
    # owner is allowed here — it is normalized to "global" downstream.
    invalid = not _validate_install_name(cap_name) or (
        owner not in ("", "global", "unknown", "any")
        and not _validate_install_name(owner)
    )
    if invalid:
        if json_output:
            print(_json.dumps({
                "operation": "install",
                "cap_spec": cap_spec,
                "status": "error",
                "error": f"invalid capability or owner name '{owner}/{cap_name}'",
            }))
        else:
            print(f"Error: invalid capability or owner name '{owner}/{cap_name}'.")
            print("  Capability and owner names must be safe path components.")
        return False

    # Resolve bare name (no owner prefix) via Exchange search
    # Skip when source/tarball/offline is provided — user brings their own
    if owner in ("", "global", "unknown", "any") and source_dir is None and from_tarball is None and not offline:
        from ._resolve import _resolve_owner_via_search
        resolved = _resolve_owner_via_search(cap_name, registry_url=registry_url)
        if resolved is not None:
            owner = resolved
        # Fallthrough: owner stays as-is ("global") if registry unreachable or no match

    cap_id = f"{owner}/{cap_name}"

    storage = StorageManager()
    registry = Registry()

    # BUG-007: Reuse existing owner on --force to prevent duplicate owners
    if force and owner in ("", "global", "unknown", "any"):
        existing_by_name = registry.get_by_name(cap_name)
        if existing_by_name and existing_by_name.owner and existing_by_name.owner != "global":
            print(f"  --force: reusing existing owner '{existing_by_name.owner}' for {cap_name}")
            owner = existing_by_name.owner
            cap_id = f"{owner}/{cap_name}"

    # Bundle roots intentionally have no client artifact, so filesystem-based
    # conflict detection cannot discover an installed bundle. Resolve an
    # explicit framework augmentation from the registry before any source or
    # network lookup. This also makes the operation work offline.
    registered_version = None if version_spec in ("latest", "stable", "") else version_spec
    registered = registry.get_capability(cap_id, registered_version)
    if (
        framework
        and registered is not None
        and not force
        and (
            registered.kind == Kind.BUNDLE
            or not _is_framework_already(
                cap_name, owner, registered.version, framework
            )
        )
    ):
        return _append_framework(
            cap_name, owner, registered.version, framework
        )

    # ── Conflict detection ─────────────────────────────────────────
    conflict = check_conflict(cap_name, owner, version_spec)
    defer_latest_conflict = version_spec in ("latest", "stable") and conflict.state in (
        ConflictState.ALREADY_INSTALLED,
        ConflictState.VERSION_MISMATCH,
    )
    if conflict.state != ConflictState.NO_CONFLICT and not defer_latest_conflict:
        if conflict.state == ConflictState.ALREADY_INSTALLED:
            if framework and not _is_framework_already(cap_name, owner, version_spec, framework):
                return _append_framework(
                    cap_name, owner, version_spec, framework
                )
            # --force: always reinstall (update framework configs, re-run npm, etc.)
            if force or yes:
                print(f"  {conflict.message} — reinstalling (--force)")
                # fall through to installation
            elif _is_interactive():
                print(f"  {conflict.message}")
                if not PromptHandler.ask(
                    f"'{cap_name}' v{conflict.existing_version or version_spec} is already installed."
                    " Reinstall to update framework configs?",
                    default=False,
                ):
                    print("  Installation skipped. Use --force to reinstall without prompting.")
                    return True
                print("  Reinstalling...")
                # fall through to installation
            else:
                print(f"  {conflict.message}")
                return True
        auto_skip = yes
        if not auto_skip:
            try:
                from ..utils.config import ConfigManager
                if ConfigManager.get("auto_overwrite", False):
                    auto_skip = True
            except Exception:
                pass
        if conflict.state == ConflictState.OWNER_MISMATCH:
            if not force:
                if json_output:
                    print(_json.dumps({
                        "operation": "install",
                        "cap_id": cap_id,
                        "version": version_spec,
                        "status": "error",
                        "error": str(conflict.message),
                        "existing_owner": conflict.existing_owner,
                    }))
                else:
                    print(f"  {conflict.message}")
                    print(f"  Existing owner: {conflict.existing_owner}")
                    print("  Use --force to override (will remove existing installation)")
                return False
            print(f"  {conflict.message}")
            print(f"  Existing owner: {conflict.existing_owner}")
            print(f"  --force: overriding owner from '{conflict.existing_owner}' to '{owner}'")
            _force_remove_conflicting_link(cap_name, conflict.existing_owner, target_framework=framework)
        elif conflict.state == ConflictState.UNRECOGNIZED:
            if not (auto_skip or PromptHandler.ask(
                f"'{cap_name}' exists but was not installed via cap. Continue?",
                default=False,
            )):
                if json_output:
                    print(_json.dumps({
                        "operation": "install",
                        "cap_id": cap_id,
                        "version": version_spec,
                        "status": "error",
                        "error": str(conflict.message),
                    }))
                else:
                    print(f"  {conflict.message}")
                    print("  Installation skipped.")
                return False
            print(f"  {conflict.message}")
            print("  Proceeding with installation...")
        elif conflict.state == ConflictState.VERSION_MISMATCH:
            if not (auto_skip or PromptHandler.ask(
                f"Upgrade '{cap_name}' from v{conflict.existing_version} to v{version_spec}?",
                default=False,
            )):
                if json_output:
                    print(_json.dumps({
                        "operation": "install",
                        "cap_id": cap_id,
                        "version": version_spec,
                        "status": "error",
                        "error": str(conflict.message),
                        "existing_version": conflict.existing_version,
                    }))
                else:
                    print(f"  {conflict.message}")
                    print(f"  Existing version: {conflict.existing_version}")
                    print("  Installation skipped.")
                return False
            print(f"  {conflict.message}")
            print(f"  Existing version: {conflict.existing_version}")
            print("  Proceeding with installation...")

    # ── Check for updates vs registry if already installed ──────────
    existing = registry.get_capability(cap_id, version_spec)
    if existing:
        from ..registry_client import RegistryClient
        client = RegistryClient.from_config()
        try:
            remote = client.get_capability(cap_id)
            if remote and remote.version != existing.version:
                print(f"Update available: {cap_id} {existing.version} → {remote.version}")
                print(f"  Run: cap update {cap_id}")
        except Exception:
            pass

    # ── Resolve source ─────────────────────────────────────────────
    source_url = None
    source_provenance = None
    if from_tarball is not None:
        resolved = _install_from_tarball(from_tarball, storage, cap_name, owner)
        if resolved is None:
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version_spec,
                    "status": "error",
                    "error": "failed to install from tarball",
                }))
            return False
        source_dir, source_url = resolved
    elif source_dir is not None:
        source_raw = str(source_dir)
        if _is_remote_source_reference(source_raw):
            resolved = _resolve_source(source_raw, version_spec=version_spec, github_token=github_token)
            if resolved is None:
                if json_output:
                    print(_json.dumps({
                        "operation": "install",
                        "cap_id": cap_id,
                        "version": version_spec,
                        "status": "error",
                        "error": f"failed to resolve source: {source_raw}",
                    }))
                return False
            source_dir, source_url = resolved
    else:
        # No --source flag: try registry fetch. For sub-skill installs the
        # fetchable unit is the repository, not the member skill.
        if offline:
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version_spec,
                    "status": "error",
                    "error": "offline mode: registry fetch skipped",
                }))
            else:
                print("  Offline mode: registry fetch skipped.")
                print("  Use --source to install from a local path.")
            return False
        fetch_id = f"{owner}/{sub_skill_repo}" if sub_skill_repo else cap_id
        fetch_name = sub_skill_repo if sub_skill_repo else cap_name
        source_dir, source_url = _fetch_from_registry(
            cap_id=fetch_id,
            cap_name=fetch_name,
            owner=owner,
            version_spec=version_spec,
            storage=storage,
            github_token=github_token,
            registry_url=registry_url,
            json_output=json_output,
        )
        if source_dir is None and sub_skill_repo:
            resolved = _resolve_source(
                f"{owner}/{sub_skill_repo}",
                version_spec=version_spec,
                github_token=github_token,
            )
            if resolved is not None:
                source_dir, source_url = resolved
        if source_dir is None:
            # Fallback to current directory
            cwd = Path.cwd()
            try:
                manifest = Manifest.detect_source_declaration(cwd)
            except ManifestDeclarationError:
                manifest = None
            if (
                manifest is not None
                and (cwd / "capability.yaml").exists()
                and manifest.name == cap_name
            ):
                source_dir = cwd
            else:
                if json_output:
                    print(_json.dumps({
                        "operation": "install",
                        "cap_id": cap_id,
                        "version": version_spec,
                        "status": "error",
                        "error": f"capability '{cap_id}' not found",
                    }))
                else:
                    print(f"  Capability '{cap_id}' not found.")
                    print("  Use --source to install from a local path.")
                return False

    source_provenance = _read_source_provenance(Path(source_dir))

    if sub_skill_repo:
        member_dir = _resolve_sub_skill_dir(source_dir, cap_name)
        if member_dir is None:
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version_spec,
                    "status": "error",
                    "error": f"sub-skill '{cap_name}' not found in repository",
                }))
            return False
        source_dir = member_dir

    try:
        source_manifest = Manifest.detect_source_declaration(source_dir)
    except ManifestDeclarationError as exc:
        if json_output:
            print(_json.dumps({
                "operation": "install",
                "cap_id": cap_id,
                "version": version_spec,
                "status": "error",
                "error": str(exc),
            }))
        else:
            print(f"Error: {exc}")
        return False
    requested_cap_id = cap_id
    canonical_cap_id = _canonical_identity(
        source_manifest, requested_cap_id, source_url
    )
    if canonical_cap_id != requested_cap_id:
        _relocate_registry_identity(
            registry,
            storage,
            requested_cap_id,
            canonical_cap_id,
            source_url=source_manifest.repository or source_url,
        )
        owner, cap_name = Registry.parse_cap_id(canonical_cap_id)
        cap_id = canonical_cap_id
        if not json_output:
            print(f"  Canonical relocation: {requested_cap_id} → {canonical_cap_id}")

    if version_spec in ["latest", "stable"]:
        version = (
            source_provenance.version
            if source_provenance is not None
            else VersionManager.detect_version(source_dir)
        )
    else:
        version = version_spec

    current = registry.get_capability(cap_id)
    if (
        version_spec in ("latest", "stable")
        and current is not None
        and current.version != version
    ):
        current_key = VersionManager.semver_key(current.version)
        resolved_key = VersionManager.semver_key(version)
        if current_key is not None and resolved_key is not None and resolved_key <= current_key:
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version,
                    "status": "unchanged",
                    "installed_version": current.version,
                    "resolved_version": version,
                }))
            else:
                print(
                    f"No newer version found for {cap_id}: "
                    f"installed {current.version}, resolved {version}."
                )
            return True

        if not json_output:
            print(f"Update available: {cap_id} {current.version} → {version}")
        if force or yes:
            if not json_output:
                print("  Replacing installed version (--yes/--force).")
        elif not _is_interactive():
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version,
                    "status": "error",
                    "error": "non-interactive session: replacement skipped",
                    "installed_version": current.version,
                    "resolved_version": version,
                }))
            else:
                print(
                    "  Non-interactive session: replacement skipped. "
                    "Re-run with --yes or --force."
                )
            return True
        elif not PromptHandler.ask(
            f"Replace {cap_id} {current.version} → {version}?",
            default=False,
        ):
            print("  Installation skipped.")
            return True
        force = True

    existing = registry.get_capability(cap_id, version)
    if existing and not (force or yes):
        if framework and not _is_framework_already(cap_name, owner, version, framework):
            return _append_framework(cap_name, owner, version, framework)
        if json_output:
            print(_json.dumps({
                "operation": "install",
                "cap_id": cap_id,
                "version": version,
                "status": "error",
                "error": f"capability '{cap_id}@{version}' already installed",
            }))
        else:
            print(f"Capability {cap_id}@{version} already installed.")
        return False

    if not cap_name and source_manifest.name:
        cap_name = source_manifest.name
        owner = source_manifest.owner or owner or "global"
        cap_id = f"{owner}/{cap_name}"

    if not skip_runtime_check:
        interactive_rt = _is_interactive() and not yes
        if not _preflight_runtimes(source_manifest, interactive=interactive_rt, yes=yes):
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version_spec,
                    "status": "error",
                    "error": "runtime preflight check failed",
                }))
            return False

    interactive = (
        _is_interactive()
        and not framework
        and not all_frameworks
        and not yes
    )
    if interactive:
        preferred = None
        try:
            from ..utils.config import ConfigManager
            preferred = ConfigManager.load().get("preferred_frameworks") or None
        except Exception:
            pass
        resolved_frameworks = _prompt_framework_selection(
            source_manifest.get_target_frameworks(),
            preferred_frameworks=preferred,
        )
    else:
        resolved_frameworks = _resolve_install_frameworks(
            source_manifest, all_frameworks=all_frameworks, framework_filter=framework
        )

    if not resolved_frameworks:
        if json_output:
            print(_json.dumps({
                "operation": "install",
                "cap_id": cap_id,
                "version": version,
                "status": "error",
                "error": f"kind '{source_manifest.kind or 'unknown'}' not supported by selected frameworks",
            }))
        else:
            print(f"  Error: '{source_manifest.kind or 'unknown'}' kind is not supported by the selected framework(s).")
        return False

    _ALLOWED_KINDS = {k.value for k in Kind}
    if source_manifest.kind not in _ALLOWED_KINDS:
        if json_output:
            print(_json.dumps({
                "operation": "install",
                "cap_id": cap_id,
                "version": version,
                "status": "error",
                "error": f"unsupported kind '{source_manifest.kind}'",
                "allowed_kinds": sorted(_ALLOWED_KINDS),
            }))
        else:
            print(f"Error: unsupported kind '{source_manifest.kind}'.")
            print(f"  Supported kinds: {', '.join(sorted(_ALLOWED_KINDS))}")
        return False

    # ── Transaction journal (CAP117-TRANSACT-004) ──────────────────────
    # Record the immutable plan and snapshot every write surface before
    # the first mutation. Any failure past this point rolls back completely.
    journal = _InstallJournal(cap_id, version)
    journal.set_plan(
        source_dir=str(source_dir) if source_dir else None,
        source_url=source_url,
        resolved_frameworks=list(resolved_frameworks),
        kind=source_manifest.kind,
    )
    journal.snapshot_adapter_surfaces(cap_name, resolved_frameworks, registry)

    # Record the existing registry row so we can restore it on rollback.
    existing_before = registry.get_capability(cap_id, version)
    journal.set_prior_cap(existing_before)

    # Persist the journal to disk before the first mutation (criterion 1).
    journal.persist()

    try:
        from ..adapters.base import ensure_package_dir

        # Pre-compute the package path so we can journal the intent
        # BEFORE the copytree.  A SIGKILL mid-copytree then knows the
        # orphaned directory must be removed during recovery.
        # Use get_package_path (no mkdir) so the journal entry exists
        # before any filesystem mutation.
        package_path = storage.get_package_path(cap_name, version, owner=owner)
        journal.record_new_path(package_path)
        journal._flush()

        package_dir = ensure_package_dir(
            storage, cap_name, version, source_dir, owner=owner,
        )

        manifest = Manifest.detect_from_directory(package_dir)
        errors = manifest.validate()
        if errors:
            for e in errors:
                print(f"Warning: {e}")
        if manifest.kind == "bundle":
            _warn_bundle_frontmatter_collisions(manifest, package_dir)

        # V11/STAB-007: warn when declared env vars never appear in the server
        # source — the korotovsky class (manifest: SLACK_BOT_TOKEN, server reads
        # SLACK_MCP_XOXP_TOKEN) yields silently non-functional servers.
        if manifest.kind == "mcp-server":
            _warn_unknown_env_vars(package_dir, manifest)

        # V13a/STAB-001 static guard: a kind=skill package without a root
        # SKILL.md is undiscoverable in skill clients. If it actually contains
        # nested member skills it is a mis-modeled multi-skill repo — refuse
        # instead of creating a dead root link.
        if (manifest.kind or "") == "skill" and not (package_dir / "SKILL.md").exists():
            from ..manifest import infer_multi_skill_members
            nested = infer_multi_skill_members(package_dir)
            if nested:
                raise RuntimeError(
                    f"{cap_id} is a multi-skill repository "
                    f"({len(nested)} member skills) declared as kind=skill"
                )
            print(f"Warning: {cap_id} has no SKILL.md — skill clients may not discover it.")

        # Install runtime dependencies before writing client configuration.
        if (
            manifest.kind == "mcp-server"
            and _has_package_json(package_dir)
            and not _is_go_project(package_dir, manifest)
        ):
            if not _install_npm_dependencies(package_dir, cap_name):
                raise RuntimeError(f"npm install failed for {cap_name}")

        # V10/STAB-004: Go MCP servers get built from the local package.
        if manifest.kind == "mcp-server" and _is_go_project(package_dir, manifest):
            build_result = _build_go_binary(package_dir, cap_name, yes=yes)
            if build_result == "failed":
                raise RuntimeError(f"could not build Go binary for {cap_name}")
            if build_result == "no-toolchain" and not (
                skip_runtime_check
                or os.environ.get("CAPACIUM_SKIP_RUNTIME_CHECK") == "1"
            ):
                raise RuntimeError(f"go toolchain required to build {cap_name}")

        attempted_frameworks: set[str] = set()
        successful_frameworks: List[str] = []
        for fw in resolved_frameworks:
            if fw in attempted_frameworks:
                continue
            attempted_frameworks.add(fw)
            try:
                from ..adapters import get_adapter
                adapter = get_adapter(fw)
            except ValueError:
                print(f"Warning: Unknown framework adapter '{fw}'. Skipping.")
                continue
            try:
                success = adapter.install_capability(
                    cap_name,
                    version,
                    package_dir,
                    owner=owner,
                    kind=manifest.kind,
                )
            except RuntimeUnavailableError as exc:
                print(f"Error: cannot install {cap_id}@{version} — required runtime unavailable.")
                print(str(exc))
                raise
            if success:
                successful_frameworks.append(fw)
                journal._flush()
            else:
                print(f"Warning: Could not install capability for framework '{fw}'. Skipping.")

        if not successful_frameworks:
            print(f"Error: Could not install {cap_id}@{version} for any selected framework.")
            raise RuntimeError("No framework succeeded")

        resolved_frameworks = successful_frameworks

        _fingerprint_excludes = evidence_exclude_patterns(["node_modules"])
        if manifest.kind == "bundle":
            sub_fingerprints = _install_bundle_members(
                manifest, owner, package_dir, registry, storage, no_lock, force=force,
                all_frameworks=all_frameworks,
            )
            fingerprint = compute_bundle_fingerprint(sub_fingerprints)
        else:
            if not json_output:
                print(f"  Computing fingerprint for {cap_name}...")
            fingerprint = compute_fingerprint(package_dir, exclude_patterns=_fingerprint_excludes)

        first_fw = resolved_frameworks[0] if resolved_frameworks else "opencode"
        if not source_url:
            source_url = source_manifest.repository or _detect_git_remote(source_dir)
        if not manifest.kind or not str(manifest.kind).strip():
            raise ValueError(f"Manifest kind is required for installation: {cap_name}")
        # Store manifest dependencies so reverse-dependency lookup works.
        dep_strings = []
        if manifest.dependencies:
            for dep_name, dep_version in manifest.dependencies.items():
                dep_strings.append(f"{dep_name}@{dep_version}")

        cap = Capability(
            owner=owner,
            name=cap_name,
            version=version,
            kind=Kind(manifest.kind),
            fingerprint=fingerprint,
            install_path=package_dir,
            installed_at=datetime.now(),
            dependencies=dep_strings,
            framework=first_fw,
            frameworks=list(resolved_frameworks),
            source_url=source_url,
            source_ref=(source_provenance.source_ref if source_provenance else None),
            source_commit=(source_provenance.source_commit if source_provenance else None),
        )

        # BUG P6-006: single atomic upsert replaces the add->get->update dance.
        registry.upsert_capability(cap)
        journal._flush()

        disposition = _install_disposition(existing_before, cap.fingerprint)
        if disposition.outcome is IngestOutcome.CONFLICT:
            if not json_output:
                print(f"Warning: Duplicate registry key {cap_id}@{version} — fingerprint differs: "
                      f"{existing_before.fingerprint[:8]} vs {cap.fingerprint[:8]}")
        _record_install_status(registry, cap_id, version, resolved_frameworks)
        for fw in resolved_frameworks:
            journal.record_adapter_status(cap_id, version, fw)
        journal._flush()

        if all_frameworks:
            kind_str = cap.kind.value
            created = create_framework_symlinks(
                package_dir=package_dir,
                cap_name=cap_name,
                owner=owner,
                version=version,
                kind=kind_str,
                fingerprint=fingerprint,
                frameworks=resolved_frameworks,
            )
            if created and not json_output:
                print(f"  Omni-symlinks created for: {', '.join(created)}")

        from .lock import enforce_lock
        if not enforce_lock(cap_id, no_lock=no_lock):
            if json_output:
                raise RuntimeError(f"Lock enforcement failed for {cap_id}@{version}")
            print(f"Install aborted: lock enforcement failed for {cap_id}@{version}")
            raise RuntimeError("Lock enforcement failed")

        StorageManager.write_meta(cap, frameworks=resolved_frameworks)
        journal._flush()

        if force or prune:
            from .gc import prune_superseded_versions

            if manifest.kind == "bundle":
                for member_id in _installed_bundle_member_refs(registry, f"{cap_id}@{version}"):
                    member_cap_id, member_version = member_id.rsplit("@", 1)
                    member_owner, member_name = Registry.parse_cap_id(member_cap_id)
                    prune_superseded_versions(
                        member_owner, member_name, member_version
                    )
            prune_superseded_versions(owner, cap_name, version)

    except BaseException as exc:
        # BaseException includes KeyboardInterrupt and SystemExit, which
        # must also trigger rollback (criterion 2 — no partial mutation).
        # Re-raise SystemExit and KeyboardInterrupt so the CLI exit code
        # propagates correctly (130 for SIGINT).
        if isinstance(exc, (SystemExit, KeyboardInterrupt)):
            if json_output:
                print(_json.dumps({
                    "operation": "install",
                    "cap_id": cap_id,
                    "version": version,
                    "status": "rolled_back",
                    "error": str(exc),
                    "plan": journal._plan,
                    "reverted": {
                        "created": [str(p) for p in journal._new_paths],
                        "changed": [str(k) for k in journal._files],
                        "reused": [
                            {
                                "cap_id": f"{journal._prior_cap.owner}/{journal._prior_cap.name}",
                                "version": journal._prior_cap.version,
                                "fingerprint": journal._prior_cap.fingerprint[:16] if journal._prior_cap.fingerprint else None,
                            }
                        ] if journal._prior_cap else [],
                        "files_restored": len(journal._files),
                        "links_restored": len(journal._links),
                        "paths_removed": len(journal._new_paths),
                        "registry_restored": journal._prior_cap is not None,
                    },
                }))
            journal.restore()
            raise
        journal.restore()
        if json_output:
            print(_json.dumps({
                "operation": "install",
                "cap_id": cap_id,
                "version": version,
                "status": "rolled_back",
                "error": str(exc),
                "plan": journal._plan,
                "reverted": {
                    "created": [str(p) for p in journal._new_paths],
                    "changed": [str(k) for k in journal._files],
                    "reused": [
                        {
                            "cap_id": f"{journal._prior_cap.owner}/{journal._prior_cap.name}",
                            "version": journal._prior_cap.version,
                            "fingerprint": journal._prior_cap.fingerprint[:16] if journal._prior_cap.fingerprint else None,
                        }
                    ] if journal._prior_cap else [],
                    "files_restored": len(journal._files),
                    "links_restored": len(journal._links),
                    "paths_removed": len(journal._new_paths),
                    "registry_restored": journal._prior_cap is not None,
                },
            }))
        else:
            print(f"Install of {cap_id}@{version} failed: {exc}")
            print("  Rolling back — all changes restored.")
        return False

    journal.commit()
    if json_output:
        print(_json.dumps({
            "operation": "install",
            "cap_id": cap_id,
            "version": version,
            "status": "applied",
            "fingerprint": fingerprint[:16],
            "plan": journal._plan,
            "applied": {
                "created": [str(p) for p in journal._new_paths],
                "changed": [str(k) for k in journal._files],
                "frameworks_installed": list(resolved_frameworks),
                "registry_upserted": True,
                "reused": [
                    {
                        "cap_id": f"{existing_before.owner}/{existing_before.name}",
                        "version": existing_before.version,
                        "fingerprint": existing_before.fingerprint[:16] if existing_before.fingerprint else None,
                    }
                ] if existing_before else [],
            },
        }))
    else:
        print(f"Installed {cap_id}@{version} (fingerprint: {fingerprint[:8]}...)")

    # ── Build + activate runtime generation (CAP117-ACTIVATE-011) ──
    # If the capability requires a RuntimeUnit, build an isolated
    # generation and atomically activate it after the committed install.
    from ..runtimes import (
        RuntimeUnit,
        SourceLock,
        SourceType,
    )
    from .exec import build_and_activate

    mcp_section = getattr(manifest, "mcp", None)
    mcp_command = mcp_section.get("command") if isinstance(mcp_section, dict) else None
    mcp_args = mcp_section.get("args") if isinstance(mcp_section, dict) else None
    if isinstance(mcp_args, list):
        mcp_args = [str(a) for a in mcp_args]
    else:
        mcp_args = None

    required_runtimes = infer_required_runtimes(manifest)
    if RuntimeUnit.needed_for(
        required_runtimes,
        mcp_command=mcp_command,
    ):
        try:
            unit = RuntimeUnit.from_manifest(
                owner=owner,
                name=cap_name,
                version=version,
                runtimes=required_runtimes,
                mcp_command=mcp_command,
                mcp_args=mcp_args,
            )
            entrypoints_raw: Dict[str, Tuple[str, ...]] = {}
            for k, v in unit.entrypoints.items():
                entrypoints_raw[k] = tuple(v.split())
            source_lock = SourceLock(
                source_url=f"capacium://{cap_id}@{version}",
                digest=fingerprint,
                source_type=SourceType.VERIFIED_LOCAL_CACHE,
                entrypoints=entrypoints_raw,
            )
            from ..adapters.mcp_config_patcher import McpConfigPatcher

            runtime_source_dir = McpConfigPatcher.resolve_entrypoint_dir(package_dir)
            workspace_dependencies = package_dir / "node_modules"
            dependency_dir = (
                str(workspace_dependencies)
                if runtime_source_dir != package_dir and workspace_dependencies.is_dir()
                else None
            )
            build_and_activate(
                unit, source_lock,
                probe_timeout=10.0,
                json_output=json_output,
                source_dir=str(runtime_source_dir),
                dependency_dir=dependency_dir,
            )
        except Exception as exc:
            # Build/activation failure does not roll back the install;
            # the capability is installed but not activated.
            if json_output:
                print(_json.dumps({
                    "operation": "activate",
                    "cap_id": cap_id,
                    "version": version,
                    "status": "activation_skipped",
                    "error": str(exc),
                }))
            else:
                print(f"  Note: runtime activation skipped — {exc}")

    # Install consent binds the exact manifest, source revision and artifact
    # digests the user just accepted, on top of the record the source already
    # carries. Only the install_consent axis changes; a capability whose
    # evidence cannot be recorded is still installed, but never pretends to
    # have recorded consent.
    try:
        from ..trust import (
            build_evidence_record,
            build_install_consent,
            read_evidence_record,
            record_install_consent,
            ORIGIN_UNKNOWN_INSTALL,
        )

        evidence = read_evidence_record(package_dir) or build_evidence_record(
            ORIGIN_UNKNOWN_INSTALL
        )
        binding = build_install_consent(
            evidence,
            package_dir,
            (source_provenance.source_commit if source_provenance else "")
            or (source_provenance.source_ref if source_provenance else "")
            or version,
            artifact_dir=source_dir,
        )
        record_install_consent(binding, package_dir)
    except Exception as exc:  # pragma: no cover - never break an install
        print(f"  Note: install consent not recorded: {exc}")
    return True


def _install_bundle_members(
    manifest: Manifest,
    owner: str,
    bundle_dir: Path,
    registry: Registry,
    storage: StorageManager,
    no_lock: bool,
    force: bool = False,
    all_frameworks: bool = False,
) -> List[str]:
    sub_fingerprints = []
    bundle_id = f"{owner}/{manifest.name}@{manifest.version}"

    for entry in manifest.capabilities:
        sub_name = entry["name"]
        source_raw = entry["source"]
        sub_version_spec = entry.get("version", "latest")
        sub_cap_id = f"{owner}/{sub_name}"

        source_path = _resolve_source_path(source_raw, bundle_dir)

        sub_version = sub_version_spec
        if sub_version_spec in ("latest", "stable"):
            sub_version = VersionManager.detect_version(source_path)

        existing = registry.get_capability(sub_cap_id, sub_version)
        if existing:
            bundle_conflict = _check_bundle_member_conflict(
                registry, sub_cap_id, sub_version, bundle_id
            )
            if bundle_conflict:
                if force:
                    print(f"    --force: reassigning {sub_cap_id} from '{bundle_conflict}' to '{bundle_id}'")
                    registry.remove_bundle_references(f"{sub_cap_id}@{sub_version}")
                else:
                    # P6-007: a shared member is already owned by another bundle,
                    # but its bytes are a genuine, already-installed dependency of
                    # this bundle too. It must still contribute its fingerprint to
                    # the bundle hash and be tracked as a member of this bundle;
                    # skipping it here makes 'cap verify' recompute a different
                    # fingerprint and falsely report TAMPERED once the physical
                    # install actually happens.
                    print(f"    Sub-capability {sub_cap_id}@{sub_version} is shared with bundle '{bundle_conflict}'.")
                    print(f"    Reusing the shared install for '{bundle_id}'.")
                    sub_fingerprints.append(existing.fingerprint)
                    registry.add_bundle_member(f"{bundle_id}", f"{sub_cap_id}@{sub_version}")
                    continue
            elif force:
                print(f"    --force: reinstalling {sub_cap_id}@{sub_version}")
            else:
                print(f"  Sub-capability {sub_cap_id}@{sub_version} already installed.")
                sub_fingerprints.append(existing.fingerprint)
                registry.add_bundle_member(f"{bundle_id}", f"{sub_cap_id}@{sub_version}")
                continue

        _install_single_sub_cap(
            sub_name, sub_version, source_path, owner, registry, storage, no_lock,
            bundle_dir=bundle_dir, force=force, all_frameworks=all_frameworks,
        )

        sub_cap = registry.get_capability(sub_cap_id, sub_version)
        if sub_cap:
            sub_fingerprints.append(sub_cap.fingerprint)
            registry.add_bundle_member(f"{bundle_id}", f"{sub_cap_id}@{sub_version}")
            print(f"  Added {sub_cap_id}@{sub_version} to bundle {bundle_id}")

    return sub_fingerprints


def _install_single_sub_cap(
    sub_name: str,
    version: str,
    source_path: Path,
    owner: str,
    registry: Registry,
    storage: StorageManager,
    no_lock: bool,
    bundle_dir: Optional[Path] = None,
    force: bool = False,
    all_frameworks: bool = False,
) -> None:
    source_path = source_path.resolve()

    # ── Validate before write ──
    # Read and validate the manifest from the source path BEFORE creating
    # any package reference or copying files. This ensures zero storage
    # writes on invalid/missing Kind.
    source_manifest = Manifest.detect_source_declaration(source_path)
    if not source_manifest.kind:
        raise ValueError(
            f"Sub-manifest {sub_name} has no 'kind' field. "
            "This manifest predates the Kind neutrality format and must be "
            "updated via the versioned migration adapter."
        )
    # Validate the Kind through the canonical boundary
    from ..kinds import validate_kind
    validate_kind(source_manifest.kind)
    # Full manifest validation — must pass before any storage write
    manifest_errors = source_manifest.validate()
    if manifest_errors:
        raise ValueError(
            f"Sub-manifest {sub_name} validation failed before write: "
            + "; ".join(manifest_errors)
        )

    # ── Only now write storage ──
    shares_bundle_storage = False
    if bundle_dir is not None:
        try:
            source_path.relative_to(bundle_dir.resolve())
            shares_bundle_storage = True
        except ValueError:
            pass

    if shares_bundle_storage:
        package_dir = storage.create_package_reference(
            sub_name, version, source_path, owner=owner
        )
    else:
        package_dir = storage.get_package_path(sub_name, version, owner=owner)
        package_dir.parent.mkdir(parents=True, exist_ok=True)
        # CAP-REC-001 R8 site (install.py:738): a bundle-member *reinstall* is
        # reached only under ``--force`` (the non-force path ``continue``s past
        # an already-installed member). Like ``remove --force`` it severs the
        # member's link under an explicit override, so it does NOT consult the
        # live-linked survival guard that protects AUTONOMOUS cleanup. Recorded
        # decision, not an unreported door.
        storage.remove_package_path(package_dir)
        shutil.copytree(source_path, package_dir)
        remove_git_metadata(package_dir)
        ensure_execution_permissions(package_dir)

    sub_kind = source_manifest.kind
    sub_frameworks = resolve_frameworks(
        source_manifest.get_target_frameworks(),
        all_frameworks=all_frameworks,
        kind=sub_kind,
    )
    for fw in sub_frameworks:
        try:
            from ..adapters import get_adapter
            adapter = get_adapter(fw)
        except ValueError:
            continue
        adapter.install_capability(sub_name, version, package_dir, owner=owner, kind=sub_kind)

    if source_manifest.kind == "bundle":
        sub_sub_fingerprints = _install_bundle_members(
            source_manifest, owner, package_dir, registry, storage, no_lock,
            force=force, all_frameworks=all_frameworks,
        )
        fingerprint = compute_bundle_fingerprint(sub_sub_fingerprints)
    else:
        fingerprint = compute_fingerprint(package_dir, exclude_patterns=evidence_exclude_patterns(["node_modules"]))

    dep_strings = []
    if source_manifest.dependencies:
        for dep_name, dep_version in source_manifest.dependencies.items():
            dep_strings.append(f"{dep_name}@{dep_version}")

    first_fw = sub_frameworks[0] if sub_frameworks else "opencode"
    source_url = source_manifest.repository or _detect_git_remote(source_path)
    capacity = Capability(
        owner=owner,
        name=sub_name,
        version=version,
        kind=Kind(source_manifest.kind),
        fingerprint=fingerprint,
        install_path=package_dir,
        installed_at=datetime.now(),
        dependencies=dep_strings,
        framework=first_fw,
        frameworks=list(sub_frameworks),
        source_url=source_url,
    )

    registry.upsert_capability(capacity)
    _record_install_status(registry, f"{owner}/{sub_name}", version, sub_frameworks)
    StorageManager.write_meta(capacity, frameworks=sub_frameworks)


def _installed_bundle_member_refs(registry: Registry, bundle_id: str) -> List[str]:
    """Return current bundle descendants leaf-first for post-success pruning."""
    ordered = []
    queue = [bundle_id]
    seen = {bundle_id}
    while queue:
        current = queue.pop(0)
        for member_id in registry.get_bundle_members(current):
            if member_id in seen:
                continue
            seen.add(member_id)
            ordered.append(member_id)
            member_cap_id, member_version = member_id.rsplit("@", 1)
            member = registry.get_capability(member_cap_id, member_version)
            if member is not None and member.kind == Kind.BUNDLE:
                queue.append(member_id)
    return list(reversed(ordered))


def _repository_identity(repository: Optional[str]) -> Optional[str]:
    if not repository:
        return None
    value = repository.strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    if ":" in value and "/" not in value.split(":", 1)[0]:
        value = value.split(":", 1)[1]
    parts = [part for part in value.split("/") if part]
    if len(parts) < 2:
        return None
    owner, name = parts[-2], parts[-1]
    return _safe_canonical_identity(f"{owner}/{name}")


def _validate_install_name(name: str) -> bool:
    """Return True when *name* is safe to use as a single path component.

    Guards against the ``cap install ..`` path-escape class: a capability name
    that is a parent traversal (``..``), a separator, a dot, or empty would
    otherwise flow into ``StorageManager.get_package_dir`` (``base / owner /
    name / version``) and escape the package store root.
    """
    if not name:
        return False
    if "/" in name:
        return False
    if name in (".", ".."):
        return False
    if Path(name).is_absolute() or "~" in name:
        return False
    return True


def _safe_canonical_identity(value: str) -> Optional[str]:
    """Return a normalized owner/name that cannot escape package storage."""
    parts = [part.strip() for part in value.split("/")]
    if len(parts) != 2:
        return None
    owner, name = parts
    if not all(_CANONICAL_ID_COMPONENT_RE.fullmatch(part) for part in (owner, name)):
        return None
    return f"{owner}/{name}"


def _canonical_identity(
    manifest: Manifest,
    requested_id: str,
    source_url: Optional[str],
) -> str:
    moved_to = (manifest.moved_to or "").strip()
    if moved_to:
        canonical_moved_to = _safe_canonical_identity(moved_to)
        if canonical_moved_to is not None:
            return canonical_moved_to
        print(f"Warning: ignoring unsafe canonical identity '{moved_to}'.")

    declared_id = None
    if manifest.owner and manifest.name and manifest.owner != "unknown":
        declared_id = _safe_canonical_identity(
            f"{manifest.owner}/{manifest.name}"
        )
    if declared_id:
        # manifest.owner/name is canonical — ALWAYS prioritize it
        return declared_id

    repository_id = _repository_identity(manifest.repository or source_url)
    if repository_id:
        requested_owner, requested_name = Registry.parse_cap_id(requested_id)
        repo_owner, repo_name = Registry.parse_cap_id(repository_id)
        if (
            repo_name.lower() == requested_name.lower()
            and repo_owner.lower() != requested_owner.lower()
        ):
            return repository_id
    return requested_id


def _relocate_registry_identity(
    registry: Registry,
    storage: StorageManager,
    old_id: str,
    new_id: str,
    source_url: Optional[str] = None,
) -> None:
    old_owner, old_name = Registry.parse_cap_id(old_id)
    new_owner, new_name = Registry.parse_cap_id(new_id)
    install_paths = {}
    for cap in registry.list_capabilities():
        if cap.owner != old_owner or cap.name != old_name:
            continue
        old_path = Path(cap.install_path) if cap.install_path else None
        expected_old = storage.get_package_path(
            old_name, cap.version, owner=old_owner
        )
        if old_path != expected_old:
            continue
        new_path = storage.get_package_path(
            new_name, cap.version, owner=new_owner
        )
        old_present = old_path.exists() or old_path.is_symlink()
        new_present = new_path.exists() or new_path.is_symlink()
        if old_present and not new_present:
            new_path.parent.mkdir(parents=True, exist_ok=True)
            old_path.rename(new_path)
            install_paths[cap.version] = new_path
        elif new_present:
            install_paths[cap.version] = new_path

    registry.relocate_capability(
        old_id,
        new_id,
        install_paths=install_paths,
        source_url=source_url,
    )
    old_name_dir = storage.base_dir / old_owner / old_name
    old_owner_dir = storage.base_dir / old_owner
    # CAP-REC-001 R8 site (install.py:889-905 relink migration): this *moves* the
    # version dir (``rename``) and then collapses the now-empty name/owner dirs
    # (``rmdir``) rather than deleting any payload. It cannot consult the
    # ``live_linked_store_paths`` guard — resolving that set runs a full reconcile,
    # which writes to the operator ``~/.capacium`` and breaks install's hermetic
    # no-side-effect contract (test_p01k_hermeticity). The rmdir is additionally
    # guarded by ``not any(...iterdir())`` so it can only ever collapse a dir that
    # is already empty; a live link's target is a non-empty payload dir and so is
    # unreachable here. A link that points at the pre-rename path after a true
    # identity change is the reconciler's ``relocation_gap`` shape, which
    # ``reconcile``/``gc`` repoints — that is the guard's lane, reached on the next
    # autonomous sweep, never synchronously from install.
    if old_name_dir.is_dir() and not any(old_name_dir.iterdir()):
        old_name_dir.rmdir()
    if old_owner_dir.is_dir() and not any(old_owner_dir.iterdir()):
        old_owner_dir.rmdir()


def _skill_frontmatter_name(skill_file: Path) -> Optional[str]:
    try:
        content = skill_file.read_text(errors="replace")
    except OSError:
        return None
    if not content.startswith("---"):
        return None
    end = content.find("---", 3)
    if end < 0:
        return None
    for line in content[3:end].splitlines():
        match = re.match(r"^name:\s*(.+)$", line.strip())
        if match:
            return match.group(1).strip().strip("'\"")
    return None


def _bundle_frontmatter_collisions(
    manifest: Manifest, bundle_dir: Path
) -> Dict[str, List[str]]:
    members_by_name: Dict[str, List[str]] = {}
    for entry in manifest.capabilities:
        member_name = str(entry.get("name", "")).strip()
        source = entry.get("source")
        if not member_name or not source:
            continue
        member_dir = _resolve_source_path(str(source), bundle_dir)
        frontmatter_name = _skill_frontmatter_name(member_dir / "SKILL.md")
        if frontmatter_name:
            members_by_name.setdefault(frontmatter_name, []).append(member_name)
    return {
        name: sorted(members)
        for name, members in sorted(members_by_name.items())
        if len(members) > 1
    }


def _warn_bundle_frontmatter_collisions(
    manifest: Manifest, bundle_dir: Path
) -> None:
    for frontmatter_name, members in _bundle_frontmatter_collisions(
        manifest, bundle_dir
    ).items():
        print(
            f"Warning: bundle frontmatter name '{frontmatter_name}' "
            f"is shared by: {', '.join(members)}"
        )


def _record_install_status(registry, cap_id: str, version: str, frameworks) -> None:
    """Record adapter_status='installed' per framework at install time so
    ``cap list --details`` reflects reality (previously only a one-time
    migration backfill set it -> fresh installs showed '○ not installed'
    although links existed). Never clobbers a 'blocked' status (UP-002): an
    upstream-broken adapter stays blocked across reinstalls."""
    try:
        existing = registry.get_adapter_statuses(cap_id, version)
    except Exception:
        existing = {}
    for fw in frameworks or []:
        cur = existing.get(fw)
        if cur is not None and cur.status == "blocked":
            continue
        try:
            registry.set_adapter_status(cap_id, version, fw, "installed")
        except Exception:
            pass


def _resolve_source_path(source_raw: str, bundle_dir: Path) -> Path:
    p = Path(source_raw)
    if p.is_absolute():
        return p
    return (bundle_dir / p).resolve()


def _resolve_sub_skill_dir(repo_dir: Path, sub_skill: str) -> Optional[Path]:
    """Locate a member skill directory inside a multi-skill repository.

    Used for 3-part IDs (V13b): only the member subtree gets installed.
    """
    from ..manifest import infer_multi_skill_members

    members = infer_multi_skill_members(repo_dir)
    if not members:
        manifest = Manifest.detect_source_declaration(repo_dir)
        if manifest.kind == "bundle":
            members = [
                m for m in manifest.capabilities
                if isinstance(m, dict) and "name" in m and "source" in m
            ]
    for member in members:
        if member["name"] == sub_skill:
            member_dir = _resolve_source_path(member["source"], repo_dir)
            if member_dir.is_dir():
                return member_dir
    print(f"  Sub-skill '{sub_skill}' not found in repository.")
    if members:
        print(f"  Available skills: {', '.join(m['name'] for m in members)}")
    else:
        print("  The repository does not look like a multi-skill repo.")
    return None


def _is_git_remote_url(value: str) -> bool:
    return value.startswith(("https://", "http://", "git@", "file://"))


def _is_remote_source_reference(value: str) -> bool:
    """Treat an existing path as local before considering shorthand URLs."""
    return not Path(value).exists() and bool(
        _is_git_remote_url(value) or _GITHUB_SHORT_RE.match(value)
    )


def _resolve_source(
    source_str: str,
    version_spec: Optional[str] = None,
    github_token: Optional[str] = None,
) -> Optional[tuple[Path, Optional[str]]]:
    if _is_remote_source_reference(source_str):
        version_filter = version_spec if version_spec not in ("latest", "stable", None) else None
        return _clone_remote_source(source_str, version_filter=version_filter, github_token=github_token)

    p = Path(source_str)
    if p.exists():
        remote = _detect_git_remote(p)
        return p, remote

    print(f"Source not found: {source_str}")
    return None


def _fetch_remote_tag_refs(repo_url: str) -> List[RemoteTag]:
    """Resolve SemVer tag refs, preferring peeled annotated-tag commits."""
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--tags", repo_url],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return []

    refs: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        try:
            commit, source_ref = line.split("\t", 1)
        except ValueError:
            continue
        if not source_ref.startswith("refs/tags/"):
            continue
        peeled = source_ref.endswith("^{}")
        base_ref = source_ref[:-3] if peeled else source_ref
        record = refs.setdefault(base_ref, {})
        record["peeled" if peeled else "object"] = commit

    tags: List[RemoteTag] = []
    for source_ref, commits in refs.items():
        tag = source_ref.removeprefix("refs/tags/")
        version = VersionManager.normalize_semver(tag)
        if VersionManager.semver_key(version) is None:
            continue
        source_commit = commits.get("peeled") or commits.get("object")
        if source_commit:
            tags.append(
                RemoteTag(
                    tag=tag,
                    version=version,
                    source_ref=source_ref,
                    source_commit=source_commit,
                )
            )
    return tags


def _select_remote_tag(
    tags: List[RemoteTag],
    version_filter: Optional[str],
) -> Optional[RemoteTag]:
    if version_filter:
        requested = VersionManager.normalize_semver(version_filter)
        return next((tag for tag in tags if tag.version == requested), None)

    stable = [tag for tag in tags if VersionManager.is_stable_semver(tag.version)]
    if not stable:
        return None
    return max(
        stable,
        key=lambda tag: (VersionManager.semver_key(tag.version), tag.tag),
    )


def _git_output(repo_dir: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return ""
    return result.stdout.strip()


def _clone_remote_source(
    source_str: str,
    version_filter: Optional[str] = None,
    github_token: Optional[str] = None,
    registry_meta: Optional[dict] = None,
) -> Optional[tuple[Path, Optional[str]]]:
    """Materialize a remote source into a temporary clone.

    *registry_meta* carries an Exchange declaration for sources that ship no
    manifest. It must be supplied by the caller **before** materialization,
    because this function generates the manifest itself when the clone has
    none; without it, a manifestless source is refused here and an explicit
    Exchange Kind is never observed.

    Callers with no declaration (direct installs) pass ``None`` and keep the
    strict refusal.
    """
    if _GITHUB_SHORT_RE.match(source_str):
        url = f"https://github.com/{source_str}.git"
    elif _is_git_remote_url(source_str):
        url = source_str
    else:
        print(f"Unrecognised source: {source_str}")
        return None

    tmp_dir = Path(tempfile.mkdtemp(prefix="cap-source-"))
    # Every exit from here on must remove the temporary clone: an
    # exception from manifest generation previously leaked it.
    _materialized = False
    try:
        clone_url = url
        if github_token and "github.com" in url:
            clone_url = url.replace("https://github.com/", f"https://{github_token}@github.com/")

        tags = _fetch_remote_tag_refs(clone_url)
        selected_tag = _select_remote_tag(tags, version_filter)

        clone_args = ["git", "clone", clone_url, str(tmp_dir / "repo")]

        display_url = url.replace("https://", "https://***@") if github_token and "github.com" in url else url
        selected_label = selected_tag.tag if selected_tag else version_filter
        print(
            f"  Cloning {display_url}"
            + (f" (tag: {selected_label})" if selected_label else "")
            + "..."
        )
        try:
            result = subprocess.run(
                clone_args,
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode != 0:
                print(f"  Clone failed: {result.stderr.strip()}")
                fs_rmtree(tmp_dir, ignore_errors=True)
                return None
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            print(f"  Clone failed: {e}")
            fs_rmtree(tmp_dir, ignore_errors=True)
            return None

        repo_dir = tmp_dir / "repo"
        if not tags:
            # A transient ls-remote failure must not make us label default-branch
            # bytes as tagless after a successful full clone.
            tags = _fetch_remote_tag_refs(str(repo_dir))
            selected_tag = _select_remote_tag(tags, version_filter)
        if version_filter and selected_tag is None:
            print(f"  Version {version_filter} not found in remote tags.")
            fs_rmtree(tmp_dir, ignore_errors=True)
            return None

        default_branch = _git_output(repo_dir, "symbolic-ref", "--quiet", "--short", "HEAD")
        if selected_tag is not None:
            checkout = subprocess.run(
                ["git", "checkout", "--detach", selected_tag.source_commit],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if checkout.returncode != 0:
                print(f"  Checkout failed: {checkout.stderr.strip()}")
                fs_rmtree(tmp_dir, ignore_errors=True)
                return None

        head_commit = _git_output(repo_dir, "rev-parse", "HEAD")
        if not head_commit:
            print("  Clone failed: unable to resolve the checked-out commit.")
            fs_rmtree(tmp_dir, ignore_errors=True)
            return None
        if selected_tag is not None and head_commit and head_commit != selected_tag.source_commit:
            print("  Checkout failed: resolved commit does not match selected tag.")
            fs_rmtree(tmp_dir, ignore_errors=True)
            return None

        resolved_commit = head_commit
        if selected_tag is not None:
            source_ref = selected_tag.source_ref
            version = selected_tag.version
        else:
            source_ref = f"refs/heads/{default_branch}" if default_branch else "HEAD"
            version = VersionManager.detect_embedded_version(repo_dir)
            if not version:
                version = f"0.0.0+{resolved_commit[:12]}"

        (repo_dir / ".capacium-version").write_text(f"{version}\n")
        _write_source_provenance(
            repo_dir,
            SourceProvenance(
                source_url=url,
                source_ref=source_ref,
                source_commit=resolved_commit,
                version=version,
            ),
        )

        manifest_paths = (
            repo_dir / "capability.yaml",
            repo_dir / "capability.yml",
            repo_dir / "capability.json",
        )
        if not any(path.exists() for path in manifest_paths):
            _auto_generate_manifest(
                repo_dir, url,
                registry_meta=registry_meta,
                resolved_version=version,
            )

        _materialized = True
        return repo_dir, url
    finally:
        if not _materialized:
            fs_rmtree(tmp_dir, ignore_errors=True)


def _fetch_remote_tags(repo_url: str) -> List[str]:
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--tags", repo_url],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode != 0:
            return []
        seen = set()
        tags = []
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            ref = line.split("\t")[1] if "\t" in line else ""
            if ref.endswith("^{}") or not ref.startswith("refs/tags/"):
                continue
            tag = ref.removeprefix("refs/tags/")
            tag = tag[1:] if tag.startswith("v") else tag
            if VersionManager.is_valid_version(tag) and tag not in seen:
                seen.add(tag)
                tags.append(tag)
        return tags
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []


class KindDeclarationRequired(ValueError):
    """Raised when an ingested source declares no canonical Capacium Kind.

    Capacium never guesses a Kind. A source that does not declare one cannot
    be packaged, and this is raised before any storage, adapter, or registry
    side effect occurs.
    """


def _resolve_declared_kind(
    raw_kind: object,
    *,
    origin: str,
    source_format: str,
) -> Tuple[str, Optional[object]]:
    """Resolve an explicitly declared Kind to its canonical value.

    Returns ``(canonical_kind_value, migration_evidence)``. The evidence is a
    :class:`~capacium.kinds.KindMigrationResult` when *raw_kind* was a legacy
    spec-only Kind, and ``None`` for an already-canonical Kind.

    A legacy Kind is only ever accepted through the canonical versioned
    migration adapter, which records the source format as evidence. There is
    no other legacy path and no inference of any sort.

    Raises :class:`KindDeclarationRequired` when no Kind is declared, and
    ``ValueError`` when a declared Kind is not recognised.
    """
    from ..kinds import is_legacy_spec_kind, migrate_legacy_kind, validate_kind

    if raw_kind is None or not str(raw_kind).strip():
        raise KindDeclarationRequired(
            f"{origin} declares no 'kind'. Capacium does not infer a Kind from "
            f"repository or file names.\n"
            f"  Fix: add a capability.yaml to the source with an explicit "
            f"'kind:' field, or install from a registry entry that declares "
            f"one.\n"
            f"  Valid kinds: {', '.join(sorted(KIND_EXAMPLES))}"
        )

    cleaned = str(raw_kind).strip()
    if is_legacy_spec_kind(cleaned):
        migration = migrate_legacy_kind(cleaned, format_version=source_format)
        return migration.migrated_kind.value, migration
    return validate_kind(cleaned).value, None


def _declared_exchange_kind(registry_meta: Optional[dict]) -> Optional[str]:
    """Return the Kind an Exchange record actually declares, or None.

    "The record exists" and "the record declares a Kind" are different
    questions. Mapping truthiness answers the first, and using it for the
    second made an Exchange entry with ``kind: ""`` look like an explicit
    declaration of nothing — which then masked a perfectly good source-format
    declaration in the repository itself.

    Returns the stripped Kind string when one is genuinely declared, and None
    when the record is absent, has no ``kind`` key, or carries an empty or
    whitespace-only value.
    """
    if not isinstance(registry_meta, dict):
        return None
    raw = registry_meta.get("kind")
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _migrate_recognized_source_format(repo_dir: Path, origin: str):
    """Resolve a Kind from a recognized non-Capacium source format.

    Detection is structural — what the source actually contains — never
    lexical. A root ``SKILL.md`` is the Agent Skills format declaring a skill;
    a ``skills/<name>/SKILL.md`` layout declares a bundle of members. Both are
    declarations written in another vocabulary, so both are migrated through
    the canonical versioned adapter and carry their source format as evidence.

    Raises :class:`KindDeclarationRequired` when nothing recognizable is
    present, before any side effect.
    """
    from ..kinds import migrate_source_format_kind, recognized_source_formats
    from ..manifest import infer_multi_skill_members

    if (repo_dir / "SKILL.md").is_file():
        return migrate_source_format_kind("agent-skill-md-v1")
    if infer_multi_skill_members(repo_dir):
        return migrate_source_format_kind("agent-skills-bundle-v1")

    raise KindDeclarationRequired(
        f"Source {origin} ships no capability manifest, no registry entry "
        f"declares its kind, and it matches no recognized source format. "
        f"Capacium does not infer a Kind from repository names.\n"
        f"  Fix: add a capability.yaml with an explicit 'kind:' field to the "
        f"source repository, then reinstall.\n"
        f"  Valid kinds: {', '.join(sorted(KIND_EXAMPLES))}\n"
        f"  Recognized source formats: "
        f"{', '.join(recognized_source_formats())}"
    )


def _auto_generate_manifest(
    repo_dir: Path,
    repo_url: str,
    registry_meta: Optional[dict] = None,
    resolved_version: Optional[str] = None,
) -> None:
    """Write a capability.yaml for a source that ships none.

    The Kind must be explicitly declared by the registry metadata. Kind is
    never inferred from repository names, topics, or directory layout: a name
    containing ``mcp``, ``bundle``, ``tool``, ``template``, or ``workflow`` is
    a naming coincidence, not a declaration, and treating it as one silently
    mis-packaged capabilities.

    Raises :class:`KindDeclarationRequired` before writing anything when no
    Kind is declared.
    """
    dest = repo_dir / "capability.yaml"
    if dest.exists():
        return

    migration = None
    declared = _declared_exchange_kind(registry_meta)

    if registry_meta is not None:
        name = registry_meta.get("name") or repo_dir.name
        owner = registry_meta.get("owner") or "unknown"
        version = resolved_version or registry_meta.get("version", "1.0.0")
        description = registry_meta.get("description") or (
            f"Auto-detected capability {name}"
        )
        if version in ("", "latest", "stable"):
            version = "1.0.0"
        tags_list = registry_meta.get("tags") or []

        if declared is not None:
            # Rule 2: an explicit Exchange Kind outranks structural evidence.
            # Rule 4: if it is unknown or invalid this raises — no silent
            # fallback to source-format recognition.
            kind, migration = _resolve_declared_kind(
                declared,
                origin=f"Registry entry for {owner}/{name}",
                source_format="registry-metadata-v1",
            )
        else:
            # Rule 3: the record exists but declares no Kind. Empty metadata is
            # not a declaration, so it must not mask a recognized source
            # format. Exchange name, owner, description, version, tags, and
            # repository are still authoritative — only the Kind comes from
            # the source.
            migration = _migrate_recognized_source_format(repo_dir, repo_url)
            kind = migration.migrated_kind.value
    else:
        # No Capacium manifest and no registry metadata at all. The only
        # accepted path is a recognized non-Capacium source format, migrated
        # explicitly with evidence. Resolved first, so an unrecognized source
        # fails closed before any tag fetch, manifest write, storage, adapter,
        # or registry side effect — never by guessing from the repository name.
        migration = _migrate_recognized_source_format(repo_dir, repo_url)
        kind = migration.migrated_kind.value

        name = repo_dir.name
        owner = "unknown"
        m = re.search(r"github\.com[:/]([^/]+)/([^/.]+)", repo_url)
        if m:
            owner = m.group(1)
            name = m.group(2)
        tags_list = []

        tags = _fetch_remote_tags(repo_url) if resolved_version is None else []
        version = resolved_version or "1.0.0"
        if tags and resolved_version is None:
            def _vk(v):
                parts = []
                for p in v.split("."):
                    try:
                        parts.append(int(p))
                    except ValueError:
                        parts.append(p)
                return tuple(parts)
            version = max(tags, key=_vk)

        description = f"Auto-detected capability {name}"

    if not version or version in ("", "latest", "stable"):
        version = "1.0.0"

    # V13/STAB-001: multi-skill layouts are attached as bundle members.
    # The declared Kind stays authoritative — a multi-skill layout is
    # structural evidence, not licence to silently re-Kind an explicit
    # declaration, which is how a declared 'skill' used to become a 'bundle'
    # without the declaring party ever being told.
    from ..manifest import infer_multi_skill_members
    discovered = infer_multi_skill_members(repo_dir)
    members = []
    if discovered:
        if kind == CapaciumKind.BUNDLE.value:
            members = discovered
            description = f"Multi-skill bundle {name} ({len(members)} skills)"
        else:
            print(
                f"  Note: {name} has a multi-skill layout ({len(discovered)} "
                f"members) but declares kind: {kind}. Declare kind: bundle in "
                f"the source to package those members."
            )

    yaml_data = {
        "kind": kind,
        "name": name,
        "version": version,
        "description": description,
        "owner": owner,
        "repository": repo_url,
    }
    if members:
        yaml_data["capabilities"] = members
    if tags_list:
        yaml_data["tags"] = tags_list
    if migration is not None:
        # Point-of-record evidence that this Kind came through the canonical
        # versioned migration adapter, not from inference.
        yaml_data["x_kind_migration"] = {
            "source_format": migration.source_format,
            "original_kind": migration.original_kind,
            "migrated_kind": migration.migrated_kind.value,
            "migration_reason": migration.migration_reason,
        }
        print(
            f"  Kind '{migration.migrated_kind.value}' migrated from "
            f"{migration.source_format} (declared by "
            f"{migration.original_kind})"
        )

    try:
        import yaml
        dest.write_text(yaml.dump(yaml_data, default_flow_style=False, sort_keys=False))
    except ImportError:
        import json
        dest.write_text(json.dumps(yaml_data, indent=2) + "\n")

    # An unknown capability starts from null publisher authority and no
    # security assessment, through the same pipeline entry the initial seed
    # uses. It cannot reach reviewed or publisher-adopted without a signed
    # event, and install consent never mutates these axes.
    from ..trust import ORIGIN_UNKNOWN_INSTALL, build_evidence_record, write_evidence_record
    write_evidence_record(repo_dir, build_evidence_record(ORIGIN_UNKNOWN_INSTALL))

    print(f"  Auto-generated capability.yaml for {owner}/{name}@{version}")


def _detect_git_remote(source_dir: Path) -> Optional[str]:
    git_dir = source_dir / ".git"
    if not git_dir.exists():
        return None
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=source_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return None


def _preflight_runtimes(
    manifest: Manifest,
    *,
    interactive: bool = False,
    yes: bool = False,
) -> bool:
    """Resolve runtime requirements before dispatching to adapters.

    In interactive mode (TTY + not --yes) prompts the user to install or
    upgrade any missing/incompatible runtimes before continuing.  In
    non-interactive mode prints a report and returns False on failure.

    Returns True when all required runtimes are present at acceptable versions
    (or no runtimes are required).
    """
    requirements = infer_required_runtimes(manifest)
    if not requirements:
        return True
    resolver = RuntimeResolver()
    statuses = resolver.resolve(requirements)
    failures = [s for s in statuses if not s.ok]
    if not failures:
        return True

    if interactive or yes:
        statuses = prompt_and_resolve_runtimes(statuses, yes=yes, resolver=resolver)
        failures = [s for s in statuses if not s.ok]
        if not failures:
            return True
        # Some runtimes still failing after attempted resolution
        print()
        print(format_failure_report(statuses))
        return False

    # Non-interactive: just report and fail
    print(format_failure_report(statuses))
    return False


def _fetch_from_registry(
    cap_id: str,
    cap_name: str,
    owner: str,
    version_spec: str,
    storage: StorageManager,
    github_token: Optional[str] = None,
    registry_url: Optional[str] = None,
    json_output: bool = False,
) -> tuple[Optional[Path], Optional[str]]:
    """Fetch a capability from the configured Exchange registry.

    Resolves the best version from the registry, downloads it into the
    cache (~/.capacium/packages/owner/name/version/), and returns the
    cache path + source URL.

    Returns (None, None) if the capability is not found in the registry.
    """
    from ..registry_client import RegistryClient

    client = RegistryClient()
    try:
        remote = client.get_detail(f"{owner}/{cap_name}", registry_url=registry_url)
    except Exception as e:
        if not json_output:
            msg = str(e).lower()
            if "404" in msg or "not found" in msg:
                print(f"  Capability '{cap_id}' not found in registry.")
                print("  Publish it first via: cap registry publish")
            else:
                print(f"  Registry unavailable: {e}")
                print("  Use --source to install from a local path, or --offline to skip network calls.")
        return None, None

    if remote is None:
        if not json_output:
            print(f"  Capability '{cap_id}' not found in registry.")
        return None, None

    repository = remote.repository
    if not repository:
        if not json_output:
            print(f"  No source repository for {cap_id}@{remote.version}")
        return None, None

    floating_version = version_spec in ("latest", "stable", "")
    requested_version = None if floating_version else version_spec
    best_version = remote.version if floating_version else version_spec

    # Explicit versions may use the cache directly. Floating installs always
    # resolve upstream first so a stale Exchange label cannot mask newer tags.
    if not floating_version:
        cache_dir = storage.get_package_dir(cap_name, best_version, owner=owner)
        if cache_dir.exists() and (cache_dir / "capability.yaml").exists():
            if not json_output:
                print(f"  Using cached {cap_id}@{best_version}")
            return cache_dir, repository
        # CAP-REC-001 R8 site (install.py:1636): a stale cache entry without a
        # manifest is cleared before re-fetch. It cannot consult the live-linked
        # guard for the same hermeticity reason as the relink migration — the
        # guard's reconcile writes to the operator home. This branch is only
        # reachable for a version whose cached tree lost its manifest (a partial
        # materialization), not a healthy live-linked install; the live-linked
        # survival question is the reconciler/gc lane's, which sweeps the cache
        # against the guard on the next autonomous pass.
        if cache_dir.exists():
            fs_rmtree(cache_dir)

    # CAPR3-P01L-A: build the Exchange declaration *before* materializing the
    # source. _clone_remote_source() generates the manifest for a clone that
    # ships none, so a declaration constructed afterwards arrives too late and
    # a manifestless source is refused despite the registry declaring its Kind.
    registry_meta = {
        "name": remote.name,
        "owner": remote.owner,
        "version": best_version or remote.version,
        "kind": remote.kind or "",
        "description": remote.description or "",
        "repository": repository,
        "tags": remote.tags or [],
    }

    resolved = _clone_remote_source(
        repository,
        version_filter=requested_version,
        github_token=github_token,
        registry_meta=registry_meta,
    )
    if resolved is None:
        return None, None
    repo_dir, resolved_url = resolved
    try:
        provenance = _read_source_provenance(repo_dir)
        if provenance is not None:
            best_version = provenance.version

        manifest = Manifest.detect_source_declaration(repo_dir)
        if best_version in ("", "0.0.0", "latest", "stable") and manifest.version:
            best_version = manifest.version
        if not manifest.name or (manifest.name == repo_dir.name and manifest.version == "1.0.0"):
            registry_meta["version"] = best_version or remote.version
            _auto_generate_manifest(
                repo_dir, repository, registry_meta=registry_meta,
            )

        # Copy into cache
        cache_dir = storage.get_package_dir(cap_name, best_version, owner=owner)
        # CAP-REC-001 R8 site (install.py:1678): materialize the freshly fetched
        # clone into the cache, clearing any prior same-version tree. Cannot
        # consult the live-linked guard (hermeticity — see the relink migration
        # note); a floating install that would overwrite a *live-linked* version
        # is gated earlier by the "no newer version found" / existing-version
        # checks, so this rmtree names a version dir that is not yet the live
        # linked generation.
        if cache_dir.exists():
            fs_rmtree(cache_dir)
        shutil.copytree(repo_dir, cache_dir)
        remove_git_metadata(cache_dir)
        ensure_execution_permissions(cache_dir)
        return cache_dir, resolved_url
    finally:
        # The clone is disposable once it has been cached, and must not
        # survive a refusal either.
        fs_rmtree(repo_dir.parent, ignore_errors=True)


def _clone_registry_repo(repo_url: str, version: str, github_token: Optional[str] = None) -> Optional[Path]:
    """Backward-compatible wrapper around exact source resolution."""
    version_filter = None if version in ("", "0.0.0", "latest", "stable") else version
    resolved = _clone_remote_source(
        repo_url,
        version_filter=version_filter,
        github_token=github_token,
    )
    return resolved[0] if resolved is not None else None


def _is_framework_already(cap_name: str, owner: str, version_spec: str, framework: str) -> bool:
    from ..adapters import get_adapter
    try:
        adapter = get_adapter(framework)
    except ValueError:
        adapter = None
    if adapter is not None and adapter.capability_exists(cap_name):
        return True

    from ..framework_detector import framework_skills_dirs
    skills_dir = framework_skills_dirs().get(framework)
    if skills_dir is not None:
        link_path = skills_dir / cap_name
        return link_path.exists()

    from ..adapters import get_adapter
    try:
        adapter = get_adapter(framework)
    except ValueError:
        return False
    return adapter.capability_exists(cap_name)


def _append_framework(
    cap_name: str,
    owner: str,
    version_spec: str,
    framework: str,
    _bundle_stack: Optional[set[str]] = None,
) -> bool:
    from ..adapters import get_adapter
    from ..framework_detector import framework_skills_dirs, create_framework_symlinks

    registry = Registry()
    cap_id = f"{owner}/{cap_name}"
    lookup_version = None if version_spec in ("latest", "stable", "") else version_spec
    existing = registry.get_capability(cap_id, lookup_version)
    if existing is None:
        print(f"  Error: {cap_id}@{version_spec} not found in registry")
        return False

    package_dir = existing.install_path
    if package_dir is None or not package_dir.exists():
        print(f"  Error: install path not found for {cap_id}@{version_spec}")
        return False

    version = existing.version
    capability_ref = f"{cap_id}@{version}"

    if existing.kind == Kind.BUNDLE:
        bundle_stack = set(_bundle_stack or ())
        if capability_ref in bundle_stack:
            print(
                f"  Error: cyclic bundle membership detected at "
                f"{capability_ref}"
            )
            return False
        bundle_stack.add(capability_ref)

        member_refs = registry.get_bundle_members(capability_ref)
        if not member_refs:
            print(
                f"  Error: installed bundle {capability_ref} has no "
                "registered members"
            )
            return False

        members: List[tuple[str, str, str, Capability]] = []
        for member_ref in member_refs:
            member_cap_id, separator, member_version = member_ref.rpartition("@")
            if not separator or not member_cap_id or not member_version:
                print(
                    f"  Error: invalid bundle member reference "
                    f"'{member_ref}' in {capability_ref}"
                )
                return False
            member_owner, member_name = Registry.parse_cap_id(member_cap_id)
            member = registry.get_capability(member_cap_id, member_version)
            if member is None:
                print(
                    f"  Error: bundle member {member_ref} is missing from "
                    "the registry"
                )
                return False
            members.append(
                (member_owner, member_name, member_version, member)
            )

        for member_owner, member_name, member_version, member in members:
            member_cap_id = f"{member_owner}/{member_name}"
            if _is_framework_already(
                member_name, member_owner, member_version, framework
            ):
                _update_registered_framework(
                    registry, member, member_cap_id, framework
                )
                print(
                    f"  Framework '{framework}' already present for "
                    f"{member_cap_id}@{member_version}"
                )
                continue
            if not _append_framework(
                member_name,
                member_owner,
                member_version,
                framework,
                _bundle_stack=bundle_stack,
            ):
                print(
                    f"  Error: could not add framework '{framework}' to "
                    f"bundle member {member_cap_id}@{member_version}"
                )
                return False

        all_frameworks = _update_registered_framework(
            registry, existing, cap_id, framework
        )
        print(
            f"  Added framework '{framework}' to bundle "
            f"{capability_ref} ({len(members)} members)"
        )
        print(f"  Frameworks: {', '.join(all_frameworks)}")
        return True

    kind_str = existing.kind.value if existing.kind else "unknown"

    try:
        adapter = get_adapter(framework)
    except ValueError:
        adapter = None

    if adapter is not None:
        success = adapter.install_capability(
            cap_name,
            version,
            package_dir,
            owner=owner,
            kind=kind_str,
        )
        if not success:
            print(
                f"  Warning: Could not install capability for framework "
                f"'{framework}'. Skipping."
            )
            return False
    else:
        # Generic skills-dir fallback for frameworks without a dedicated
        # adapter. Registered adapters are preferred because they resolve the
        # current HOME and project scope dynamically.
        skills_dir = framework_skills_dirs().get(framework)
        if skills_dir is None:
            print(f"  Unknown framework: {framework}")
            return False
        fingerprint = existing.fingerprint
        trust_state = "untrusted"
        created = create_framework_symlinks(
            package_dir=package_dir,
            cap_name=cap_name,
            owner=owner,
            version=version,
            kind=kind_str,
            fingerprint=fingerprint,
            frameworks=[framework],
            trust_state=trust_state,
        )
        from ..models import SKILL_LAYER_KIND_VALUES
        if kind_str in SKILL_LAYER_KIND_VALUES and framework not in created:
            print(
                f"  Warning: Could not install capability for framework "
                f"'{framework}'. Skipping."
            )
            return False

    all_frameworks = _update_registered_framework(
        registry, existing, cap_id, framework
    )

    print(f"  Added framework '{framework}' to {cap_id}@{version}")
    print(f"  Frameworks: {', '.join(all_frameworks)}")
    return True


def _update_registered_framework(
    registry: Registry,
    existing: Capability,
    cap_id: str,
    framework: str,
) -> List[str]:
    all_frameworks = (
        list(existing.frameworks)
        if existing.frameworks
        else [existing.framework]
        if existing.framework
        else []
    )
    if framework not in all_frameworks:
        all_frameworks.append(framework)

    updated = Capability(
        owner=existing.owner,
        name=existing.name,
        version=existing.version,
        kind=existing.kind,
        fingerprint=existing.fingerprint,
        install_path=existing.install_path,
        installed_at=existing.installed_at,
        dependencies=existing.dependencies,
        framework=existing.framework,
        frameworks=all_frameworks,
        source_url=existing.source_url,
        source_ref=existing.source_ref,
        source_commit=existing.source_commit,
    )
    registry.update_capability(updated)
    _record_install_status(
        registry, cap_id, existing.version, [framework]
    )
    return all_frameworks


def _is_interactive() -> bool:
    import sys
    return sys.stdin.isatty()


def _prompt_framework_selection(
    manifest_frameworks: Optional[List[str]] = None,
    preferred_frameworks: Optional[List[str]] = None,
) -> List[str]:
    detected = sorted(detect_active_frameworks())

    available = detected

    if not available:
        return ["opencode"]

    if len(available) == 1:
        print(f"\n  One framework detected: {available[0]}")
        return available

    print("\n  Detected frameworks on this system:")
    for i, fw in enumerate(available, 1):
        marker = ""
        if manifest_frameworks and fw in set(manifest_frameworks):
            marker = "  ← declared in manifest"
        print(f"    [{i}] {fw}{marker}")

    print("\n  Install to which frameworks?")
    print(f"    [a] All detected ({len(available)})")
    print(f"    [1-{len(available)}] Select by number (comma-separated)")
    print("    [Enter] = a")

    try:
        choice = input("  > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return available

    if not choice or choice == "a":
        return available

    indices = []
    for part in choice.split(","):
        part = part.strip()
        if part.isdigit():
            idx = int(part) - 1
            if 0 <= idx < len(available):
                indices.append(idx)
            else:
                print(f"  Invalid selection: {part} (out of range 1-{len(available)})")
                return available

    if not indices:
        return available

    return [available[i] for i in indices]


def _resolve_install_frameworks(
    manifest: Manifest,
    all_frameworks: bool = False,
    framework_filter: Optional[str] = None,
) -> List[str]:
    preferred = None
    from ..utils.config import ConfigManager
    try:
        from ..utils.config import ConfigManager
        cfg = ConfigManager.load()
        preferred = cfg.get("preferred_frameworks") or None
    except Exception:
        pass
    return resolve_frameworks(
        manifest.get_target_frameworks(),
        all_frameworks=all_frameworks,
        framework_filter=framework_filter,
        preferred_frameworks=preferred,
        # CAPR3-P01L-B: pass the manifest's Kind through rather than supplying
        # an empty-string default at the sink. `kind` is a required Manifest
        # field, so `or ""` never substituted anything — it only planted a
        # hardcoded empty Kind at a dispatch sink. Unsupported and legacy
        # Kinds are still rejected upstream with an actionable message.
        kind=manifest.kind,
    )


class PromptHandler:
    @staticmethod
    def ask(prompt: str, default: bool = False) -> bool:
        yes_str = "Y" if default else "y"
        no_str = "N" if not default else "n"
        choice = f"[{yes_str}/{no_str}]"
        try:
            answer = input(f"  {prompt} {choice} ").strip().lower()
            if not answer:
                return default
            return answer in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            print()
            return default


def _force_remove_conflicting_link(cap_name: str, existing_owner: str, target_framework: Optional[str] = None) -> None:
    from ..framework_detector import framework_skills_dirs

    for fw_name, skills_dir in framework_skills_dirs().items():
        if target_framework and fw_name != target_framework:
            continue
        link_path = skills_dir / cap_name
        if not link_path.exists():
            continue
        meta_path = link_path / ".cap-meta.json"
        if not meta_path.exists():
            continue
        try:
            import json as _json
            meta = _json.loads(meta_path.read_text())
        except (_json.JSONDecodeError, OSError):
            continue
        if meta.get("owner") == existing_owner:
            # CAP-REC-001 R8 site (install.py:2069): this is an *explicit
            # --force owner-override*, the one install path that severs a live
            # harness link by design — the operator asked the new owner to
            # replace the old one, exactly like ``remove --force``. It therefore
            # does NOT consult the live-linked survival guard, which protects
            # AUTONOMOUS cleanup from severing a healthy link. Recorded decision,
            # not an unreported door: the guard's subject is "no autonomous path
            # severs a healthy link", and a user-initiated owner switch is not
            # autonomous.
            print(f"  Removing old installation from {fw_name}...")
            fs_rmtree(link_path, ignore_errors=True)
            if not target_framework:
                cap_id = f"{existing_owner}/{cap_name}"
                try:
                    registry = Registry()
                    registry.remove_capability(cap_id)
                except Exception:
                    pass

    # Config-backed frameworks (e.g. claude-desktop)
    from ..adapters import get_adapter
    for fw_name in ("claude-desktop",):
        if target_framework and fw_name != target_framework:
            continue
        try:
            adapter = get_adapter(fw_name)
        except ValueError:
            continue
        if adapter.capability_exists(cap_name):
            print(f"  Removing old installation from {fw_name} config...")
            # Call the MCP removal branch directly. Routing through
            # remove_capability(kind=CapaciumKind.MCP.value) pushed a hardcoded
            # Kind into a dispatch sink purely to select this branch; these
            # frameworks are MCP config surfaces, so say so explicitly.
            adapter.remove_mcp_server(cap_name, existing_owner)


def _check_bundle_member_conflict(
    registry: Registry,
    sub_cap_id: str,
    sub_version: str,
    requesting_bundle_id: str,
) -> Optional[str]:
    member_key = f"{sub_cap_id}@{sub_version}"
    bundle_ids = registry.get_bundle_ids_for_member(member_key)
    if not bundle_ids:
        return None
    for bundle_id in bundle_ids:
        if bundle_id != requesting_bundle_id:
            return bundle_id
    return None


def check_conflict(
    cap_name: str,
    owner: str,
    version_spec: str,
) -> ConflictResult:
    from ..framework_detector import framework_skills_dirs

    for fw_name, skills_dir in framework_skills_dirs().items():
        link_path = skills_dir / cap_name
        if not link_path.exists():
            continue
        meta_path = link_path / ".cap-meta.json"
        if not meta_path.exists():
            return ConflictResult(
                state=ConflictState.UNRECOGNIZED,
                existing_name=cap_name,
                message=f"'{cap_name}' exists in {fw_name} but was not installed via cap.",
            )
        try:
            import json as _json
            meta = _json.loads(meta_path.read_text())
        except (_json.JSONDecodeError, OSError):
            return ConflictResult(
                state=ConflictState.UNRECOGNIZED,
                existing_name=cap_name,
                message=f"'{cap_name}' exists in {fw_name} but .cap-meta.json is unreadable.",
            )
        meta_owner = meta.get("owner", "")
        meta_version = meta.get("version", "")
        meta_name = meta.get("name", cap_name)
        if meta_owner != owner:
            return ConflictResult(
                state=ConflictState.OWNER_MISMATCH,
                existing_owner=meta_owner,
                existing_version=meta_version,
                existing_name=meta_name,
                message=f"'{cap_name}' in {fw_name} is owned by '{meta_owner}' (requested: '{owner}').",
            )
        if meta_name == cap_name and meta_version == version_spec:
            return ConflictResult(
                state=ConflictState.ALREADY_INSTALLED,
                existing_owner=meta_owner,
                existing_version=meta_version,
                existing_name=meta_name,
                message=f"'{cap_name}' v{meta_version} is already installed in {fw_name}.",
            )
        if meta_name == cap_name and meta_version != version_spec:
            return ConflictResult(
                state=ConflictState.VERSION_MISMATCH,
                existing_owner=meta_owner,
                existing_version=meta_version,
                existing_name=meta_name,
                message=f"'{cap_name}' v{meta_version} is installed in {fw_name}. Requested v{version_spec}.",
            )

    # Check config-backed frameworks (e.g. claude-desktop) via adapter
    from ..adapters import get_adapter
    for fw_name in ("claude-desktop",):
        try:
            adapter = get_adapter(fw_name)
        except ValueError:
            continue
        if adapter.capability_exists(cap_name):
            return ConflictResult(
                state=ConflictState.ALREADY_INSTALLED,
                existing_name=cap_name,
                message=f"'{cap_name}' already exists in {fw_name} config.",
            )

    return ConflictResult(state=ConflictState.NO_CONFLICT)


def _detect_name_from_tarball(tarball_path: str) -> Optional[str]:
    import tarfile
    archive = Path(tarball_path)
    if not archive.exists():
        return None
    try:
        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                if member.name.endswith("capability.yaml") or member.name.endswith("capability.yml"):
                    if "/" not in member.name and "\\" not in member.name:
                        f = tf.extractfile(member)
                        if f:
                            content = f.read().decode("utf-8", errors="replace")
                            try:
                                import yaml
                                data = yaml.safe_load(content)
                            except ImportError:
                                import json
                                data = json.loads(content)
                            if isinstance(data, dict) and data.get("name"):
                                print(f"  Auto-detected capability: {data['name']}")
                                return str(data["name"])
                        break
            # Handle tarballs with a top-level directory
            members = tf.getmembers()
            for member in members:
                parts = member.name.split("/")
                if len(parts) >= 2 and parts[1] in ("capability.yaml", "capability.yml"):
                    f = tf.extractfile(member)
                    if f:
                        content = f.read().decode("utf-8", errors="replace")
                        try:
                            import yaml
                            data = yaml.safe_load(content)
                        except ImportError:
                            import json
                            data = json.loads(content)
                        if isinstance(data, dict) and data.get("name"):
                            print(f"  Auto-detected capability: {data['name']}")
                            return str(data["name"])
                    break
    except Exception:
        pass
    return None


def _safe_extract_all(
    tf: "tarfile.TarFile",
    dest: Path,
    tarball_path: str,
) -> None:
    """Extract a tarball without directory traversal.

    :py:meth:`TarFile.extractall` gained a ``filter='data'`` argument that
    rejects absolute paths, ``..`` parent escapes, hard/soft links that
    resolve outside the extract root, and dangerous special files — but only
    on Python >= 3.12. On older interpreters the generic ``extract`` path is
    used, so this helper applies the same member sanitization manually: every
    member whose path is absolute or would escape the destination is rejected
    before it touches the filesystem.
    """
    try:
        tf.extractall(dest, filter="data")
    except TypeError:
        # Python < 3.12 has no extractall(filter=...) signature.
        _extract_with_traversal_guard(tf, dest, tarball_path)


def _extract_with_traversal_guard(
    tf: "tarfile.TarFile",
    dest: Path,
    tarball_path: str,
) -> None:
    dest_root = dest.resolve()
    for member in tf.getmembers():
        member_path = Path(member.name)
        if member_path.is_absolute():
            raise tarfile.TarError(
                f"Refusing to extract absolute path from tarball {tarball_path}: {member.name}"
            )
        candidate = dest_root / member.name
        try:
            candidate.resolve().relative_to(dest_root)
        except ValueError:
            raise tarfile.TarError(
                f"Refusing to extract path escaping the destination "
                f"from tarball {tarball_path}: {member.name}"
            )
        if member.islnk() or member.issym():
            link_target = member.linkname
            if os.path.isabs(link_target) or any(
                part == ".." for part in Path(link_target).parts
            ):
                raise tarfile.TarError(
                    f"Refusing to extract unsafe link from tarball {tarball_path}: "
                    f"{member.name} -> {link_target}"
                )
    tf.extractall(dest)


def _install_from_tarball(
    tarball_path: str,
    storage: StorageManager,
    cap_name: str,
    owner: str,
) -> Optional[tuple[Path, Optional[str]]]:
    archive = Path(tarball_path)
    if not archive.exists():
        print(f"  Tarball not found: {tarball_path}")
        return None
    if archive.suffix not in (".gz", ".tgz") or not str(archive).endswith((".tar.gz", ".tgz")):
        print(f"  Expected .tar.gz file: {tarball_path}")
        return None

    tmp_dir = Path(tempfile.mkdtemp(prefix="cap-tarball-"))
    try:
        with tarfile.open(archive, "r:gz") as tf:
            _safe_extract_all(tf, tmp_dir, tarball_path)
    except (tarfile.TarError, OSError) as e:
        print(f"  Failed to extract tarball: {e}")
        fs_rmtree(tmp_dir, ignore_errors=True)
        return None

    entries = list(tmp_dir.iterdir())
    if not entries:
        print("  Tarball is empty")
        fs_rmtree(tmp_dir, ignore_errors=True)
        return None

    extract_dir = entries[0]
    if len(entries) == 1 and extract_dir.is_dir():
        source_dir = extract_dir
    else:
        source_dir = tmp_dir

    manifest = Manifest.detect_source_declaration(source_dir)
    if manifest.name == source_dir.name and manifest.version == "1.0.0" and not (source_dir / "capability.yaml").exists():
        print("  Tarball does not contain a valid capability (no capability.yaml)")
        fs_rmtree(tmp_dir, ignore_errors=True)
        return None

    # An empty owner (e.g. ``cap install --from-tarball file.tar.gz /name``) is
    # a bare global name — normalize it to the canonical owner here, matching
    # the contract stated by the outer guard in ``install_capability``.
    if not owner:
        owner = "global"

    if not _validate_install_name(cap_name) or not _validate_install_name(owner):
        print("  Error: invalid capability or owner name supplied for tarball install.")
        fs_rmtree(tmp_dir, ignore_errors=True)
        return None

    package_dir = storage.get_package_dir(cap_name, manifest.version, owner=owner)
    # CAP-REC-001 R8 site (install.py:2245): a tarball install materializes a
    # freshly supplied artifact into the store. Reinstalling an existing version
    # from a tarball is an explicit operator action (they named the file); like
    # ``remove --force`` it replaces the version dir under that explicit request,
    # so it does NOT consult the live-linked survival guard that protects
    # AUTONOMOUS cleanup. ``--prune`` after a tarball install still routes the
    # superseded-generation removal through the guarded ``prune_superseded_versions``.
    if package_dir.exists():
        fs_rmtree(package_dir)
    shutil.copytree(source_dir, package_dir)
    remove_git_metadata(package_dir)
    ensure_execution_permissions(package_dir)

    source_url = manifest.repository or _detect_git_remote(package_dir)
    fs_rmtree(tmp_dir, ignore_errors=True)
    return package_dir, source_url


def _has_package_json(package_dir: Path) -> bool:
    """Check if a package.json exists in the package directory."""
    from ..adapters.mcp_config_patcher import McpConfigPatcher

    runtime_dir = McpConfigPatcher.resolve_entrypoint_dir(package_dir)
    return (runtime_dir / "package.json").exists()


def _is_go_project(package_dir: Path, manifest: Manifest) -> bool:
    """True when the package is Go-based (go.mod or declared go runtime).

    A declared node runtime overrides — mixed projects that genuinely ship a
    node MCP server alongside Go sources still get their npm deps installed.
    """
    runtimes = getattr(manifest, "runtimes", None) or {}
    if "node" in runtimes:
        return False
    if "go" in runtimes:
        return True
    return (package_dir / "go.mod").exists()


_ENV_SCAN_SUFFIXES = {".go", ".py", ".js", ".ts", ".mjs", ".cjs", ".rs", ".sh",
                      ".md", ".json", ".yaml", ".yml", ".toml", ".env.example"}


def _warn_unknown_env_vars(package_dir: Path, manifest: Manifest) -> None:
    """Warn for manifest mcp.env vars that never occur in the package source.

    Heuristic guard for the korotovsky class: a declared env var the server
    does not read means the credential mapping is wrong and the server will
    start unauthenticated or not at all.
    """
    mcp = getattr(manifest, "mcp", None) or {}
    declared = list((mcp.get("env") or {}).keys())
    if not declared:
        return

    unknown = set(declared)
    scanned = 0
    for path in package_dir.rglob("*"):
        if not unknown or scanned > 2000:
            break
        if not path.is_file() or path.suffix not in _ENV_SCAN_SUFFIXES:
            continue
        if any(part in ("node_modules", ".git", "vendor", "dist")
               for part in path.parts):
            continue
        if path.name == "capability.yaml":
            continue
        scanned += 1
        try:
            content = path.read_text(errors="replace")
        except OSError:
            continue
        unknown = {var for var in unknown if var not in content}

    for var in sorted(unknown):
        print(f"  Warning: declared env var '{var}' does not appear anywhere "
              f"in the package source — the server may not know it. "
              f"Check the upstream docs for the correct variable name.")


def _go_build_target(package_dir: Path, cap_name: str) -> Optional[str]:
    """Resolve the go build target by convention: cmd/<name>, first cmd/*
    with a main.go, or the package root when it holds a main.go."""
    cmd_dir = package_dir / "cmd"
    if (cmd_dir / cap_name / "main.go").exists():
        return f"./cmd/{cap_name}"
    if cmd_dir.is_dir():
        for sub in sorted(cmd_dir.iterdir()):
            if (sub / "main.go").exists():
                return f"./cmd/{sub.name}"
    if (package_dir / "main.go").exists():
        return "."
    return None


def _build_go_binary(package_dir: Path, cap_name: str, yes: bool = False) -> str:
    """V10/STAB-004: build the Go MCP server from the LOCAL package so client
    configs reference a binary instead of 'go run ...@latest' network fetches.

    Returns "built", "no-target", "no-toolchain" or "failed". Never invokes
    brew under CAPACIUM_SANDBOX; runtime provisioning is the install
    preflight's job — this step only builds.
    """
    target = _go_build_target(package_dir, cap_name)
    if target is None:
        print(f"  Warning: no go build target found for {cap_name} "
              "(no main.go, no cmd/*/main.go) — skipping binary build.")
        return "no-target"

    if not shutil.which("go"):
        # The runtime gate normally aborts earlier; defensive double-check.
        print("  Warning: go toolchain not available — server binary not built.")
        return "no-toolchain"

    bin_dir = package_dir / "bin"
    bin_dir.mkdir(exist_ok=True)
    binary = bin_dir / cap_name
    print(f"  Building Go binary from local package ({target})...")
    try:
        result = subprocess.run(
            ["go", "build", "-o", str(binary), target],
            cwd=package_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"  go build failed: {exc}")
        return "failed"
    if result.returncode != 0:
        print(f"  go build failed:\n{result.stderr.strip()[:800]}")
        return "failed"
    print(f"  Built {binary.relative_to(package_dir)}")
    if binary.exists():
        try:
            import stat
            st = binary.stat()
            binary.chmod(st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass
        return "built"
    return "failed"


def _install_npm_dependencies(package_dir: Path, cap_name: str) -> bool:
    """Run npm install/ci in the package directory. Returns True on success."""
    import shutil as sht
    from ..adapters.mcp_config_patcher import McpConfigPatcher

    runtime_dir = McpConfigPatcher.resolve_entrypoint_dir(package_dir)

    npm_path = sht.which("npm")
    if npm_path is None:
        print("  Error: npm is not available on this system.")
        print(f"  Cannot install Node.js dependencies for MCP server '{cap_name}'.")
        print("  Install Node.js and npm: https://nodejs.org/")
        return False

    has_lock = (runtime_dir / "package-lock.json").exists()
    if has_lock:
        cmd = [npm_path, "ci", "--production"]
        print(f"  Running npm ci in {runtime_dir}...")
    else:
        cmd = [npm_path, "install", "--production"]
        print(f"  Running npm install in {runtime_dir}...")

    try:
        result = subprocess.run(
            cmd,
            cwd=str(runtime_dir),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            print(f"  npm failed: {result.stderr.strip() or result.stdout.strip()}")
            return False
        if result.stdout.strip():
            for line in result.stdout.strip().split("\n")[-3:]:
                print(f"    {line}")
        print("  npm dependencies installed successfully.")
        return True
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"  npm install timed out or failed: {e}")
        return False
