"""Portable project bundles for sharing and collaboration.

A bundle is either a zip archive or a folder containing a verbatim copy of a
project's artifacts (manifest, datasets, pipeline, analyses, dashboards, model,
formats, experiments, reports) plus:

* ``BUNDLE.json`` -- format/version, project identity, creation time and one
  SHA-256 checksum per file;
* ``README.md`` -- how to open the bundle.

Bundles are data, never code: importing one only copies files that are listed in
the metadata, validates every relative path, and refuses to escape the destination
directory. Use ``verify_bundle`` before trusting a bundle from someone else.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .kernel.provenance import utc_now_iso
from .project.manifest import MANIFEST_FILENAME, sha256_file, validate_relative_path
from .version import __version__

if TYPE_CHECKING:
    from .project.store import Project

BUNDLE_FORMAT = "data-studio-bundle"
BUNDLE_VERSION = "1.0"
BUNDLE_METADATA = "BUNDLE.json"
BUNDLE_README = "README.md"

#: Files at the project root that belong to a bundle.
SHARED_FILES = (MANIFEST_FILENAME,)
#: Project directories copied into a bundle.
SHARED_DIRECTORIES = (
    "datasets",
    "steps",
    "analyses",
    "dashboards",
    "models",
    "reports",
    "formats",
    "experiments",
)


class PublishError(ValueError):
    """A bundle could not be created, verified or imported."""


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _project_files(
    root: Path, *, include_datasets: bool, include_reports: bool
) -> list[Path]:
    files: list[Path] = []
    for name in SHARED_FILES:
        candidate = root / name
        if candidate.is_file():
            files.append(candidate)
    for directory in SHARED_DIRECTORIES:
        if directory == "datasets" and not include_datasets:
            continue
        if directory == "reports" and not include_reports:
            continue
        base = root / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            parts = path.relative_to(root).parts
            if any(part.startswith(".") or part == "__pycache__" for part in parts):
                continue
            if path.suffix == ".tmp":
                continue
            files.append(path)
    return files


@dataclass(frozen=True, slots=True)
class BundleEntry:
    """One file recorded in the bundle metadata."""

    path: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        validate_relative_path(self.path)
        if self.size < 0:
            raise PublishError("Bundle entry size must be non-negative.")
        if not isinstance(self.sha256, str) or len(self.sha256) != 64:
            raise PublishError("Bundle entry checksum must be a SHA-256 hex digest.")

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BundleEntry:
        if not isinstance(payload, dict):
            raise PublishError("Bundle entries must be objects.")
        try:
            return cls(
                path=str(payload["path"]),
                size=int(payload["size"]),
                sha256=str(payload["sha256"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, PublishError):
                raise
            raise PublishError(f"Invalid bundle entry: {exc}") from exc


@dataclass(frozen=True, slots=True)
class PublishResult:
    """What was written by :func:`publish_project`."""

    destination: Path
    project: str
    project_id: str
    created_at: str
    entries: tuple[BundleEntry, ...]

    @property
    def files(self) -> int:
        return len(self.entries)

    @property
    def bytes(self) -> int:
        return sum(entry.size for entry in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "destination": str(self.destination),
            "project": self.project,
            "project_id": self.project_id,
            "created_at": self.created_at,
            "files": self.files,
            "bytes": self.bytes,
            "entries": [entry.to_dict() for entry in self.entries],
        }


def _readme(
    project_name: str,
    entries: tuple[BundleEntry, ...],
    created_at: str,
    destination: Path,
) -> str:
    lines = [
        f"# {project_name} - Data Studio bundle",
        "",
        f"Created {created_at} by Data Studio {__version__}.",
        f"Bundle: `{destination.name}` ({len(entries)} files, "
        f"{sum(entry.size for entry in entries):,} bytes).",
        "",
        "## Open it",
        "",
        "```powershell",
        "# verify every checksum first",
        f"data-studio bundle-verify {destination.name}",
        "",
        "# extract into a new folder",
        f"data-studio bundle-import {destination.name} shared-project",
        "",
        "# or open it directly in the workspace",
        "data-studio serve --project shared-project",
        "```",
        "",
        "## Contents",
        "",
        "| Path | Bytes |",
        "|---|---|",
    ]
    for entry in entries[:50]:
        lines.append(f"| `{entry.path}` | {entry.size:,} |")
    if len(entries) > 50:
        lines.append(f"| ... {len(entries) - 50} more files | |")
    lines.extend(
        [
            "",
            "The bundle contains data and project documents only - no executable code.",
            "",
        ]
    )
    return "\n".join(lines)


def _write_metadata(
    destination: Path,
    metadata: dict[str, Any],
    readme: str,
    files: list[Path],
    entries: tuple[BundleEntry, ...],
) -> None:
    payload = json.dumps(metadata, indent=2, ensure_ascii=False) + "\n"
    if destination.suffix.lower() == ".zip":
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.stem}-", suffix=".zip.tmp", dir=destination.parent
        )
        temporary = Path(temporary_name)
        try:
            os.close(descriptor)
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(BUNDLE_METADATA, payload)
                archive.writestr(BUNDLE_README, readme)
                for path, entry in zip(files, entries, strict=True):
                    archive.write(path, entry.path)
            os.replace(temporary, destination)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return

    temporary_dir = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent)
    )
    try:
        (temporary_dir / BUNDLE_METADATA).write_text(payload, encoding="utf-8", newline="\n")
        (temporary_dir / BUNDLE_README).write_text(readme, encoding="utf-8", newline="\n")
        for path, entry in zip(files, entries, strict=True):
            target = temporary_dir / entry.path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        os.replace(temporary_dir, destination)
    except BaseException:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise


def publish_project(
    project: Project,
    destination: str | Path,
    *,
    include_datasets: bool = True,
    include_reports: bool = True,
    overwrite: bool = False,
) -> PublishResult:
    """Write a portable bundle (zip or folder) for a project."""

    root = Path(project.root).resolve()
    target = Path(destination).expanduser()
    target = (
        (Path.cwd() / target).resolve() if not target.is_absolute() else target.resolve()
    )
    if target == root or target.is_relative_to(root):
        raise PublishError("Bundle destination must be outside the project folder.")
    if target.exists():
        if not overwrite:
            raise FileExistsError(f"Bundle destination already exists: {target}")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)

    files = _project_files(
        root, include_datasets=include_datasets, include_reports=include_reports
    )
    if not files:
        raise PublishError("The project has nothing to publish.")
    entries = tuple(
        BundleEntry(
            path=_relative(root, path),
            size=path.stat().st_size,
            sha256=sha256_file(path),
        )
        for path in files
    )
    created_at = utc_now_iso()
    metadata = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "app_version": __version__,
        "created_at": created_at,
        "project": {"name": project.name, "id": project.project_id},
        "totals": {"files": len(entries), "bytes": sum(e.size for e in entries)},
        "entries": [entry.to_dict() for entry in entries],
    }
    readme = _readme(project.name, entries, created_at, target)
    _write_metadata(target, metadata, readme, files, entries)
    return PublishResult(
        destination=target,
        project=project.name,
        project_id=project.project_id,
        created_at=created_at,
        entries=entries,
    )


def _load_metadata(bundle: Path) -> dict[str, Any]:
    bundle = Path(bundle)
    if bundle.is_dir():
        path = bundle / BUNDLE_METADATA
        if not path.is_file():
            raise PublishError(f"Not a Data Studio bundle (no {BUNDLE_METADATA}).")
        text = path.read_text(encoding="utf-8")
    elif bundle.is_file():
        try:
            with zipfile.ZipFile(bundle) as archive:
                text = archive.read(BUNDLE_METADATA).decode("utf-8")
        except (zipfile.BadZipFile, KeyError) as exc:
            raise PublishError(f"Not a Data Studio bundle: {exc}") from exc
    else:
        raise FileNotFoundError(f"Bundle does not exist: {bundle}")
    try:
        metadata = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PublishError(f"Bundle metadata is not valid JSON: {exc}") from exc
    if not isinstance(metadata, dict) or metadata.get("format") != BUNDLE_FORMAT:
        raise PublishError("Not a Data Studio bundle (wrong format).")
    if str(metadata.get("version")) != BUNDLE_VERSION:
        raise PublishError(
            f"Unsupported bundle version {metadata.get('version')!r}; "
            f"this build reads {BUNDLE_VERSION}."
        )
    if not isinstance(metadata.get("entries"), list):
        raise PublishError("Bundle metadata has no entry list.")
    return metadata


def _entry_payload(bundle: Path, path: str) -> bytes:
    if bundle.is_dir():
        return (bundle / path).read_bytes()
    with zipfile.ZipFile(bundle) as archive:
        return archive.read(path)


def verify_bundle(bundle: str | Path) -> dict[str, Any]:
    """Check metadata, paths, sizes and checksums of a bundle."""

    location = Path(bundle)
    problems: list[str] = []
    try:
        metadata = _load_metadata(location)
    except (PublishError, FileNotFoundError) as exc:
        return {
            "ok": False,
            "bundle": str(location),
            "files": 0,
            "bytes": 0,
            "problems": [str(exc)],
        }
    entries: list[BundleEntry] = []
    for index, payload in enumerate(metadata["entries"]):
        try:
            entries.append(BundleEntry.from_dict(payload))
        except PublishError as exc:
            problems.append(f"entry {index}: {exc}")
    for entry in entries:
        try:
            data = _entry_payload(location, entry.path)
        except (FileNotFoundError, KeyError, OSError, zipfile.BadZipFile) as exc:
            problems.append(f"{entry.path}: missing ({exc})")
            continue
        if len(data) != entry.size:
            problems.append(f"{entry.path}: size {len(data)} != {entry.size}")
            continue
        if sha256(data).hexdigest() != entry.sha256:
            problems.append(f"{entry.path}: checksum mismatch")
    project = metadata.get("project") or {}
    return {
        "ok": not problems,
        "bundle": str(location),
        "format": metadata.get("format"),
        "version": metadata.get("version"),
        "project": project,
        "created_at": metadata.get("created_at"),
        "files": len(entries),
        "bytes": sum(entry.size for entry in entries),
        "problems": problems,
    }


def _safe_target(root: Path, relative: str) -> Path:
    validate_relative_path(relative)
    resolved_root = root.resolve()
    candidate = (resolved_root / relative).resolve()
    if not candidate.is_relative_to(resolved_root):
        raise PublishError(f"Bundle path escapes the destination: {relative!r}.")
    return candidate


def import_bundle(
    bundle: str | Path,
    destination: str | Path,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Verify a bundle and extract its project into a new folder."""

    report = verify_bundle(bundle)
    if not report["ok"]:
        raise PublishError("Bundle is not valid: " + "; ".join(report["problems"]))
    metadata = _load_metadata(Path(bundle))
    target = Path(destination).expanduser()
    if target.exists():
        if not overwrite:
            raise FileExistsError(f"Destination already exists: {target}")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.mkdir(parents=True)
    entries = [BundleEntry.from_dict(item) for item in metadata["entries"]]
    location = Path(bundle)
    try:
        for entry in entries:
            target_path = _safe_target(target, entry.path)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(_entry_payload(location, entry.path))
        if not (target / MANIFEST_FILENAME).is_file():
            raise PublishError(f"Bundle has no {MANIFEST_FILENAME}.")
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    project = metadata.get("project") or {}
    return {
        "destination": str(target),
        "project": project,
        "files": len(entries),
        "bytes": sum(entry.size for entry in entries),
    }


__all__ = [
    "BUNDLE_FORMAT",
    "BUNDLE_METADATA",
    "BUNDLE_README",
    "BUNDLE_VERSION",
    "BundleEntry",
    "PublishError",
    "PublishResult",
    "import_bundle",
    "publish_project",
    "verify_bundle",
]
