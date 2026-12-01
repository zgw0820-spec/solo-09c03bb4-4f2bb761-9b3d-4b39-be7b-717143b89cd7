"""Tests for install ordering and the ZIP bundle."""

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from app.packaging import build_bundle_zip, install_order
from app.repo import load_repository
from app.solver import HostRequest, InstalledPackage, build_plan

DEMO_REPO = Path(__file__).resolve().parent.parent / "repo"


@pytest.fixture(scope="module")
def repo():
    return load_repository(DEMO_REPO)


def _plan(repo, budget=10_000_000):
    a = HostRequest(
        name="host-a", architecture="amd64", foreign_architectures=(),
        installed={"libc6": InstalledPackage("libc6", "2.36-9")},
        wanted=("webapp",),
    )
    b = HostRequest(
        name="host-b", architecture="amd64", foreign_architectures=(),
        installed={"libc6": InstalledPackage("libc6", "2.36-9")},
        wanted=("sys-utils", "webapp"),
    )
    result = build_plan(repo, a, b, budget=budget)
    assert result.ok
    return result.plan


def test_install_order_respects_dependencies(repo):
    plan = _plan(repo)
    for solution in (plan.host_a, plan.host_b):
        order = install_order(solution, repo)
        seen = set()
        for entry in order:
            for group in (*entry.pre_depends, *entry.depends):
                for alt in group.alternatives:
                    target = solution.selected.get(alt.name)
                    if target is not None:
                        assert target.name in seen, (
                            f"{entry.name} installed before its dep {target.name}"
                        )
            seen.add(entry.name)


def test_bundle_zip_layout_and_dedup(repo):
    plan = _plan(repo)
    payload, stats = build_bundle_zip(plan, repo, ("host-a", "host-b"))
    zf = zipfile.ZipFile(io.BytesIO(payload))
    names = zf.namelist()

    # Every union package appears exactly once in the pool.
    pool = [n for n in names if n.startswith("pool/")]
    assert len(pool) == len(plan.union_keys) == stats.deb_count
    assert len(pool) == len(set(pool))

    # Manifests + checksums + readme.
    assert "SHA256SUMS" in names
    assert "README.txt" in names
    manifests = [n for n in names if n.startswith("manifests/")]
    assert len(manifests) == 4  # manifest + order file per host

    # The install-order file references only files inside the ZIP.
    for order_name in (n for n in manifests if n.endswith(".install-order.txt")):
        for line in zf.read(order_name).decode().splitlines():
            assert line in names

    # SHA256SUMS matches the actual archived payloads.
    sums = {
        path: digest
        for digest, path in (
            line.split("  ", 1)
            for line in zf.read("SHA256SUMS").decode().splitlines()
            if line.strip()
        )
    }
    for name in pool:
        assert hashlib.sha256(zf.read(name)).hexdigest() == sums[name]

    # Manifest content: name/version lines in install order.
    manifest = zf.read("manifests/host-1-host-a.manifest").decode()
    assert "webapp" in manifest and "libcurl4" in manifest
    assert f"host bytes (before cross-host dedup): {plan.host_a.host_bytes}" in manifest


def test_bundle_rejects_tampered_file_at_packaging_time(repo, monkeypatch, tmp_path):
    # Rebuild a tiny repo, then tamper a file after loading to prove the
    # packaging-time re-verification guard works.
    import shutil

    src = DEMO_REPO
    dst = tmp_path / "repo"
    shutil.copytree(src, dst)
    local_repo = load_repository(dst)
    plan = _plan(local_repo)
    target = next(iter(plan.union_keys))
    deb = dst / local_repo.packages[target].filename
    deb.write_bytes(deb.read_bytes()[:-16] + b"\x00" * 16)
    with pytest.raises(RuntimeError, match="SHA-256 re-check"):
        build_bundle_zip(plan, local_repo, ("host-a", "host-b"))
