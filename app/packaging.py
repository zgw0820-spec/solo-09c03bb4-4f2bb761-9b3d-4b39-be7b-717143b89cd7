"""Build the offline USB bundle: a ZIP of deduplicated .deb files.

Layout inside the ZIP::

    pool/main/<name>_<version>_<arch>.deb
    manifests/host-<n>.manifest        ordered dpkg install list + reasons
    manifests/host-<n>.install-order.txt
    SHA256SUMS                         checksum of every shipped .deb
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import dataclass

from .dependencies import DependencyGroup
from .repo import PackageEntry, Repository
from .solver import HostSolution, Plan


def _entry_groups(entry: PackageEntry) -> list[DependencyGroup]:
    return [*entry.pre_depends, *entry.depends]


def install_order(solution: HostSolution, repo: Repository) -> list[PackageEntry]:
    """Topological order: dependencies before dependents (Kahn's algorithm)."""
    selected = solution.selected
    indegree: dict[str, int] = {name: 0 for name in selected}
    dependents: dict[str, set[str]] = {name: set() for name in selected}

    for name, entry in selected.items():
        deps: set[str] = set()
        for group in _entry_groups(entry):
            for alt in group.alternatives:
                if alt.name in selected and selected.get(alt.name) is not None:
                    if alt.name != name:
                        deps.add(alt.name)
                # Virtual provider inside the selection.
                for prov_name in selected:
                    if alt.name in selected[prov_name].provides:
                        if prov_name != name:
                            deps.add(prov_name)
        for dep in deps:
            dependents[dep].add(name)
            indegree[name] += 1

    ready = sorted(n for n, d in indegree.items() if d == 0)
    order: list[PackageEntry] = []
    while ready:
        name = ready.pop(0)
        order.append(selected[name])
        for dependent in sorted(dependents[name]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)
        ready.sort()

    if len(order) != len(selected):
        # Dependency cycle: fall back to deterministic name order. dpkg can
        # configure cyclic deps; unpacking still works.
        remaining = sorted(set(selected) - {e.name for e in order})
        order.extend(selected[n] for n in remaining)
    return order


def _manifest_lines(
    solution: HostSolution, order: list[PackageEntry], host_label: str
) -> str:
    lines = [
        f"# Install manifest for {host_label}",
        "# Install with: sudo dpkg -i $(cat host-install-order.txt)",
        "# name\tversion\tarchitecture\tsize_bytes\tsha256",
    ]
    for entry in order:
        lines.append(
            f"{entry.name}\t{entry.version}\t{entry.architecture}\t"
            f"{entry.size}\t{entry.sha256}"
        )
    lines.append("")
    lines.append(f"# total packages: {len(order)}")
    lines.append(f"# host bytes (before cross-host dedup): {solution.host_bytes}")
    return "\n".join(lines) + "\n"


@dataclass
class BundleStats:
    deb_count: int
    uncompressed_bytes: int
    zip_bytes: int
    shared_count: int


def build_bundle_zip(
    plan: Plan,
    repo: Repository,
    host_labels: tuple[str, str],
    *,
    compress: bool = False,
) -> tuple[bytes, BundleStats]:
    """Return the ZIP payload as bytes (deduplicated .deb pool + manifests)."""
    buffer = io.BytesIO()
    # .deb files are already ar archives of compressed data; store them.
    zf = zipfile.ZipFile(
        buffer,
        mode="w",
        compression=zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED,
        compresslevel=6,
    )
    sums: list[str] = []
    uncompressed = 0
    written: set[str] = set()

    with zf:
        for index, (solution, label) in enumerate(
            zip((plan.host_a, plan.host_b), host_labels, strict=True), start=1
        ):
            order = install_order(solution, repo)
            zf.writestr(
                f"manifests/host-{index}-{label}.manifest",
                _manifest_lines(solution, order, label),
            )
            zf.writestr(
                f"manifests/host-{index}-{label}.install-order.txt",
                "".join(f"pool/main/{e.filename.split('/')[-1]}\n" for e in order),
            )

        for key in sorted(plan.union_keys):
            entry = repo.packages[key]
            arcname = f"pool/main/{entry.filename.split('/')[-1]}"
            if arcname in written:
                continue
            written.add(arcname)
            data = (repo.root / entry.filename).read_bytes()
            # Re-verify at packaging time; a corrupt file must never ship.
            actual = hashlib.sha256(data).hexdigest()
            if actual != entry.sha256:
                raise RuntimeError(
                    f"{entry.filename} failed SHA-256 re-check at packaging time"
                )
            zf.writestr(arcname, data)
            sums.append(f"{entry.sha256}  {arcname}")
            uncompressed += len(data)
        zf.writestr("SHA256SUMS", "\n".join(sums) + "\n")
        zf.writestr(
            "README.txt",
            "Offline .deb bundle produced by the offline-deb-web tool.\n"
            "1. Copy this ZIP to the USB stick and unzip it on each host.\n"
            "2. Follow manifests/host-<n>/*.install-order.txt and run:\n"
            "     sudo dpkg -i $(cat manifests/host-<n>-<host>.install-order.txt)\n"
            "3. Fix any remaining configuration with: sudo apt-get -f install\n"
            "   (not needed when every dependency was included).\n",
        )

    payload = buffer.getvalue()
    return payload, BundleStats(
        deb_count=len(written),
        uncompressed_bytes=uncompressed,
        zip_bytes=len(payload),
        shared_count=len(plan.shared_keys),
    )
