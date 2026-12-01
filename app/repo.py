"""On-disk package repository: Packages index plus the .deb pool.

The repository is loaded once at startup.  Every .deb referenced by the
index is hashed; entries whose file is missing or whose SHA-256 does not
match the index are *excluded* (and reported), so the solver never sees a
package that cannot actually be copied to the USB stick.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from .dependencies import DependencyGroup, parse_provides, parse_relations


@dataclass(frozen=True)
class PackageEntry:
    name: str
    version: str
    architecture: str
    filename: str  # relative to the repository root
    size: int
    sha256: str
    depends: tuple[DependencyGroup, ...]
    pre_depends: tuple[DependencyGroup, ...]
    provides: dict[str, str | None]
    raw: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return self.name, self.version


def _deb822_iter(text: str) -> list[dict[str, str]]:
    """Tiny deb822 paragraph parser (RFC 2822-style, folded lines)."""
    paragraphs: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    last_key: str | None = None
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        if line.strip() == "":
            if current is not None:
                paragraphs.append(current)
                current = None
            last_key = None
            continue
        if line[0].isspace():  # continuation line
            if current is None or last_key is None:
                raise ValueError(f"folded line outside a paragraph: {line!r}")
            current[last_key] += "\n" + line.strip()
            continue
        if ":" not in line:
            raise ValueError(f"line without colon in index: {line!r}")
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if current is None:
            current = {}
        current[key] = value
        last_key = key
    if current is not None:
        paragraphs.append(current)
    return paragraphs


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


@dataclass
class ExcludedEntry:
    name: str
    version: str
    filename: str
    reason: str


@dataclass
class Repository:
    root: Path
    packages: dict[tuple[str, str], PackageEntry]
    by_name: dict[str, list[PackageEntry]]
    provides: dict[str, list[tuple[PackageEntry, str | None]]]
    excluded: list[ExcludedEntry]
    index_path: Path

    def candidate_versions(self, name: str) -> list[PackageEntry]:
        return list(self.by_name.get(name, ()))

    def find(self, name: str, version: str) -> PackageEntry | None:
        return self.packages.get((name, version))


def load_repository(root: str | Path, index_name: str = "Packages") -> Repository:
    root = Path(root).resolve()
    index_path = root / index_name
    if not index_path.is_file():
        raise FileNotFoundError(f"Packages index not found: {index_path}")

    text = index_path.read_text(encoding="utf-8")
    entries: dict[tuple[str, str], PackageEntry] = {}
    excluded: list[ExcludedEntry] = []

    for para in _deb822_iter(text):
        try:
            name = para["Package"]
            version = para["Version"]
            arch = para["Architecture"]
            filename = para["Filename"]
            size = int(para.get("Size", "0"))
            sha256 = para.get("SHA256", "").lower().strip()
        except KeyError as exc:
            raise ValueError(f"index paragraph missing required field {exc}: {para}") from exc

        deb_path = (root / filename).resolve()
        # Guard against index entries escaping the repository root.
        if root not in deb_path.parents:
            excluded.append(
                ExcludedEntry(name, version, filename, "index path escapes repository root")
            )
            continue
        if not deb_path.is_file():
            excluded.append(ExcludedEntry(name, version, filename, ".deb file missing"))
            continue
        actual_sha = _sha256_file(deb_path)
        if sha256 and actual_sha != sha256:
            excluded.append(
                ExcludedEntry(
                    name,
                    version,
                    filename,
                    f"SHA-256 mismatch: index={sha256[:16]}... file={actual_sha[:16]}...",
                )
            )
            continue
        if not sha256:
            excluded.append(ExcludedEntry(name, version, filename, "index has no SHA256"))
            continue

        entry = PackageEntry(
            name=name,
            version=version,
            architecture=arch,
            filename=filename,
            size=size,
            sha256=sha256,
            depends=tuple(parse_relations(para.get("Depends"))),
            pre_depends=tuple(parse_relations(para.get("Pre-Depends"))),
            provides=parse_provides(para.get("Provides")),
            raw=para,
        )
        if entry.key in entries:
            raise ValueError(f"duplicate index entry for {name} {version}")
        entries[entry.key] = entry

    by_name: dict[str, list[PackageEntry]] = {}
    provides: dict[str, list[tuple[PackageEntry, str | None]]] = {}
    for entry in entries.values():
        by_name.setdefault(entry.name, []).append(entry)
        for virtual, provided_version in entry.provides.items():
            provides.setdefault(virtual, []).append((entry, provided_version))

    from functools import cmp_to_key

    from .version import compare_versions

    for versions in by_name.values():
        versions.sort(key=cmp_to_key(lambda a, b: compare_versions(a.version, b.version)))

    return Repository(
        root=root,
        packages=entries,
        by_name=by_name,
        provides=provides,
        excluded=excluded,
        index_path=index_path,
    )
