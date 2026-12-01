#!/usr/bin/env python3
"""Generate the demo offline repository (run with: python3 -I scripts/build_repo.py).

Creates up to 12 .deb files under repo/pool/main plus a deb822 Packages index
with real sizes and SHA-256 checksums.  One package (broken-pkg) is corrupted
after the index is written, so the web app demonstrates checksum exclusion and
re-selection of an alternative dependency.

The .deb files are dummy payloads (deterministic repeated bytes), not real
ar archives -- only size/hash matter for planning; dpkg itself never runs here.
"""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT / "repo"
POOL = REPO / "pool" / "main"


@dataclass
class Pkg:
    name: str
    version: str
    size: int
    depends: str = ""
    pre_depends: str = ""
    provides: str = ""
    arch: str = "amd64"
    corrupt: bool = False
    extra: dict[str, str] = field(default_factory=dict)


PACKAGES = [
    Pkg("libssl3", "3.0.11-1~deb12u2", 1_200_000,
        "libc6 (>= 2.36)"),
    Pkg("libtls2", "2.8.9-2", 140_000,
        "libc6 (>= 2.34)"),
    Pkg("libicu72", "72.1-3", 1_800_000,
        "libc6 (>= 2.34)"),
    Pkg("libjson-c5", "0.16-2", 90_000,
        "libc6 (>= 2.34)"),
    Pkg("libcurl4", "7.88.1-10+deb12u5", 320_000,
        "libc6 (>= 2.34), libssl3 (>= 3.0.0) | libtls2 (>= 2.8.0)"),
    Pkg("libxml2", "2.9.14+dfsg-1.3~deb12u1", 260_000,
        "libc6 (>= 2.35), libicu72 (>= 70) | libjson-c5 (>= 0.15)"),
    Pkg("webapp", "1.4.2-1", 80_000,
        "libc6 (>= 2.36), libcurl4 (>= 7.80), libxml2 (>= 2.9)",
        pre_depends="libc6 (>= 2.34)"),
    Pkg("sys-utils", "3.2.0-1", 120_000,
        # First alternative is the checksum-corrupted package; after it is
        # excluded the solver must re-select libtls2.
        "libc6 (>= 2.34), broken-pkg | libtls2 (>= 2.8.0)"),
    Pkg("db-tools", "2.0.0-1", 200_000,
        "libc6 (>= 2.34), libicu72 (>= 72.1)"),
    Pkg("monitoring", "0.9.1-1", 70_000,
        "libc6 (>= 2.34), sys-utils (>= 3.0)",
        provides="metric-agent (= 0.9.1)"),
    Pkg("agent-compat", "1.0.0-1", 45_000,
        "libc6 (>= 2.34), metric-agent (>= 0.9)"),
    Pkg("broken-pkg", "0.1.0-1", 60_000,
        "libc6 (>= 2.34), libneverexisted (>= 1.0)",
        corrupt=True),
]


def payload(pkg: Pkg) -> bytes:
    seed = f"offline-deb-demo::{pkg.name}::{pkg.version}\n".encode()
    repeats = pkg.size // len(seed) + 1
    return (seed * repeats)[: pkg.size]


def main() -> None:
    if POOL.exists():
        shutil.rmtree(POOL)
    POOL.mkdir(parents=True)

    paragraphs: list[str] = []
    assert len(PACKAGES) <= 12, "requirement: at most 12 preloaded .deb files"

    for pkg in PACKAGES:
        filename = f"{pkg.name}_{pkg.version}_{pkg.arch}.deb"
        data = payload(pkg)
        if pkg.corrupt:
            # Record the checksum of the *original* payload, then damage the
            # file on disk to simulate transport corruption.
            indexed = data
            data = data[:-512] + b"\x00" * 512
        else:
            indexed = data
        (POOL / filename).write_bytes(data)
        sha = hashlib.sha256(indexed).hexdigest()

        para = [
            f"Package: {pkg.name}",
            f"Version: {pkg.version}",
            f"Architecture: {pkg.arch}",
            "Priority: optional",
            "Section: misc",
            "Maintainer: Offline Demo <demo@example.invalid>",
            f"Filename: pool/main/{filename}",
            f"Size: {len(indexed)}",
            f"SHA256: {sha}",
            "Description: demo payload for the offline .deb planner",
            " Long description line.",
        ]
        if pkg.depends:
            para.append(f"Depends: {pkg.depends}")
        if pkg.pre_depends:
            para.append(f"Pre-Depends: {pkg.pre_depends}")
        if pkg.provides:
            para.append(f"Provides: {pkg.provides}")
        for key, value in pkg.extra.items():
            para.append(f"{key}: {value}")
        paragraphs.append("\n".join(para))

    (REPO / "Packages").write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")
    print(f"wrote {len(PACKAGES)} .deb files and Packages index under {REPO}")
    print("corrupted on purpose:",
          ", ".join(p.name for p in PACKAGES if p.corrupt))


if __name__ == "__main__":
    main()
