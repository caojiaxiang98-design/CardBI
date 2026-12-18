"""Canonical paths in a RAW Package Contract v1 directory."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RawPackagePaths:
    """Immutable paths to every file defined by RAW Package Contract v1."""

    manifest: Path
    data: Path
    cli_result: Path
    digest: Path
    complete: Path

    def __post_init__(self) -> None:
        """Prevent construction with renamed files or paths from mixed roots."""
        package_root = self.manifest.parent
        expected = (
            package_root / "manifest.json",
            package_root / "data.csv",
            package_root / "cli-result.json",
            package_root / "data.csv.sha256",
            package_root / "COMPLETE",
        )
        actual = (self.manifest, self.data, self.cli_result, self.digest, self.complete)
        if actual != expected:
            raise ValueError("RAW package paths must be fixed files beneath one package root")

    @classmethod
    def from_root(cls, package_root: Path) -> "RawPackagePaths":
        """Build all fixed contract paths beneath one package root."""
        return cls(
            manifest=package_root / "manifest.json",
            data=package_root / "data.csv",
            cli_result=package_root / "cli-result.json",
            digest=package_root / "data.csv.sha256",
            complete=package_root / "COMPLETE",
        )


@dataclass(frozen=True, slots=True)
class RawSourceEvidencePaths:
    """Fixed producer-extension paths retained beside a RAW v1 package."""

    source_export: Path
    digest: Path
    metadata: Path

    def __post_init__(self) -> None:
        package_root = self.source_export.parent
        expected = (
            package_root / "source-export.csv",
            package_root / "source-export.csv.sha256",
            package_root / "source-evidence.json",
        )
        if (self.source_export, self.digest, self.metadata) != expected:
            raise ValueError(
                "RAW source evidence paths must be fixed files beneath one package root"
            )

    @classmethod
    def from_root(cls, package_root: Path) -> "RawSourceEvidencePaths":
        return cls(
            source_export=package_root / "source-export.csv",
            digest=package_root / "source-export.csv.sha256",
            metadata=package_root / "source-evidence.json",
        )
