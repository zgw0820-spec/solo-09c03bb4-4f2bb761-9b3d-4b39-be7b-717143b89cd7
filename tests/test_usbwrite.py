"""Tests for the USB shift-archive write engine (app.usbwrite).

Covers the behaviours demanded by the task:
* layout + atomic publication of the two host manifests only after all
  packages pass SHA-256 verification;
* content dedup (same digest stored once) and same-name/different-digest
  coexistence;
* cumulative byte accounting (existing + in-flight + missing) against the
  web-filled limit, including the "remainder only covers missing packages"
  case;
* old shifts staying usable when a new shift exceeds the limit;
* frozen original plan per shift + mismatch rejection;
* restart/resume that copies only missing or hash-failed packages, including
  in-place repair of a tampered file.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path

import pytest

from app.repo import load_repository
from app.solver import HostRequest, InstalledPackage, build_plan
from app.usbwrite import (
    BadManifestName,
    ManifestNotReady,
    ShiftNotFound,
    ShiftPlanMismatch,
    UsbStick,
    build_shift_plan,
    scan_inventory,
    sha256_file,
)

DEMO_REPO = Path(__file__).resolve().parent.parent / "repo"


@pytest.fixture(scope="module")
def repo():
    return load_repository(DEMO_REPO)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def solve_plan(
    repo,
    *,
    a_wanted=("webapp",),
    b_wanted=("sys-utils", "webapp"),
    budget=3_000_000,
    a_installed=("libc6", "coreutils"),
    b_installed=("libc6",),
    a_name="host-a",
    b_name="host-b",
):
    def host(name, wanted, installed):
        return HostRequest(
            name=name,
            architecture="amd64",
            foreign_architectures=(),
            installed={n: InstalledPackage(n, "2.36-9+deb12u3") for n in installed},
            wanted=tuple(wanted),
        )

    result = build_plan(
        repo,
        host(a_name, a_wanted, a_installed),
        host(b_name, b_wanted, b_installed),
        budget,
    )
    assert result.ok, f"plan not feasible: {result.failures} {result.space}"
    return result.plan


def make_shift(repo, shift_id, plan, budget=None):
    dump = {
        "usb_bytes": plan.budget if budget is None else budget,
        "host_a": {"name": plan.host_a.host, "wanted": list(plan.host_a.selected)},
        "host_b": {"name": plan.host_b.host, "wanted": list(plan.host_b.selected)},
    }
    return build_shift_plan(shift_id, dump, plan, repo)


def _verify_order_files(stick: UsbStick, shift_id: str) -> None:
    """Every path referenced by an install-order file must exist and hash ok."""
    mdir = stick.shift_dir(shift_id) / "manifests"
    sums: dict[str, str] = {}
    for line in (mdir / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, rel = line.split("  ", 1)
            sums[rel] = digest
    assert sums, "SHA256SUMS is empty"
    for order in mdir.glob("*.install-order.txt"):
        for line in order.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            target = (order.parent / line).resolve()
            assert target.is_file(), f"order path missing: {line}"
            rel_from_manifest = os.path.relpath(target, mdir)
            assert hashlib.sha256(target.read_bytes()).hexdigest() == sums[rel_from_manifest]


# --------------------------------------------------------------------------- #
# Happy path / layout / publication gate
# --------------------------------------------------------------------------- #
def test_write_creates_stick_layout_and_publishes_verified_manifests(
    tmp_path, repo
):
    stick = UsbStick(tmp_path / "usb")
    plan = solve_plan(repo)
    shift = make_shift(repo, "day-01", plan)

    view = stick.write_shift(shift, repo)

    assert view["status"] == "ready"
    assert view["ready"] is True
    assert view["error"] is None
    assert len(view["packages"]) == len(plan.union_keys) == 6
    assert all(p["status"] == "verified" for p in view["packages"])

    sdir = stick.shift_dir("day-01")
    assert (sdir / "shift.json").is_file()
    assert (sdir / "state.json").is_file()
    assert (sdir / "READY").is_file()
    mdir = sdir / "manifests"
    names = {p.name for p in mdir.iterdir() if p.is_file()}
    assert {
        "host-1-host-a.manifest",
        "host-1-host-a.install-order.txt",
        "host-2-host-b.manifest",
        "host-2-host-b.install-order.txt",
        "SHA256SUMS",
        "README.txt",
    } <= names

    # The header's dpkg command must reference the real order file name.
    assert "sudo dpkg -i $(cat host-1-host-a.install-order.txt)" in (
        mdir / "host-1-host-a.manifest"
    ).read_text(encoding="utf-8")
    assert "sudo dpkg -i $(cat host-2-host-b.install-order.txt)" in (
        mdir / "host-2-host-b.manifest"
    ).read_text(encoding="utf-8")

    # Every pool deb is byte-identical to the source repository package.
    for pkg in shift.packages:
        stored = stick.root / next(
            p["store_path"] for p in view["packages"] if p["sha256"] == pkg.sha256
        )
        assert stored.is_file()
        assert sha256_file(stored) == pkg.sha256

    _verify_order_files(stick, "day-01")

    report = stick.verify_shift("day-01")
    assert report["all_ok"] is True

    # The frozen plan record carries the request and a stable fingerprint.
    frozen = json.loads((sdir / "shift.json").read_text(encoding="utf-8"))
    assert frozen["shift_id"] == "day-01"
    assert frozen["fingerprint"] == shift.fingerprint()
    assert frozen["request"]["usb_bytes"] == 3_000_000
    assert [h["name"] for h in frozen["hosts"]] == ["host-a", "host-b"]

    # Manifest accessor works for whitelisted files.
    assert stick.manifest_file("day-01", "SHA256SUMS").is_file()


def test_manifest_access_gated_before_ready(tmp_path, repo):
    stick = UsbStick(tmp_path / "usb")
    shift = make_shift(repo, "soon", solve_plan(repo))
    # Simulate a shift record that exists but has not published.
    stick.ensure_layout()
    sdir = stick.shift_dir("soon")
    sdir.mkdir(parents=True)
    from app.usbwrite import atomic_write_json

    atomic_write_json(sdir / "shift.json", shift.to_dict())
    with pytest.raises(ManifestNotReady):
        stick.manifest_file("soon", "SHA256SUMS")
    # Name validation happens after the shift is known but before readiness.
    with pytest.raises(BadManifestName):
        stick.manifest_file("soon", "../shift.json")


# --------------------------------------------------------------------------- #
# Dedup across shifts + same-name/different-digest coexistence
# --------------------------------------------------------------------------- #
def test_second_shift_same_content_is_deduplicated(tmp_path, repo):
    stick = UsbStick(tmp_path / "usb")
    plan = solve_plan(repo)

    v1 = stick.write_shift(make_shift(repo, "day-01", plan), repo)
    assert v1["ready"]
    deb_count_after_first = scan_inventory(stick.root).deb_count
    assert deb_count_after_first == 6

    v2 = stick.write_shift(make_shift(repo, "night-02", plan), repo)
    assert v2["ready"]
    acc = v2["accounting"]
    assert acc["needed_bytes"] == 0
    assert acc["needed_content_count"] == 0
    assert acc["reused_package_count"] == 6
    assert all(p["status"] == "verified" for p in v2["packages"])

    # Identical content occupies exactly one file per digest on the stick.
    inv = scan_inventory(stick.root)
    assert inv.deb_count == 6
    index = json.loads((stick.root / "pool/.content-index.json").read_text())
    assert len(index["contents"]) == 6

    # Both shifts are independently usable with their own manifest sets.
    _verify_order_files(stick, "day-01")
    _verify_order_files(stick, "night-02")
    assert stick.manifest_file("night-02", "host-1-host-a.manifest").is_file()


def _build_named_repo(root: Path, *, name="dup", version="1.0", data: bytes) -> Repository:
    pool = root / "pool" / "main"
    pool.mkdir(parents=True, exist_ok=True)
    filename = f"pool/main/{name}_{version}_amd64.deb"
    (root / filename).write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    para = "\n".join(
        [
            f"Package: {name}",
            f"Version: {version}",
            "Architecture: amd64",
            f"Filename: {filename}",
            f"Size: {len(data)}",
            f"SHA256: {sha}",
        ]
    )
    (root / "Packages").write_text(para + "\n", encoding="utf-8")
    return load_repository(root)


def _single_package_plan(repo: Repository, sid: str, budget=10_000_000):
    plan = solve_plan(
        repo,
        a_wanted=("dup",),
        b_wanted=("dup",),
        budget=budget,
        a_installed=(),
        b_installed=(),
    )
    return make_shift(repo, sid, plan, budget=budget)


def test_same_filename_different_digest_coexist(tmp_path):
    usb = tmp_path / "usb"
    stick = UsbStick(usb)

    repo_a = _build_named_repo(tmp_path / "repo-a", data=b"content-A-" * 1000)
    repo_b = _build_named_repo(tmp_path / "repo-b", data=b"content-B-different" * 1000)
    sha_a = hashlib.sha256(b"content-A-" * 1000).hexdigest()
    sha_b = hashlib.sha256(b"content-B-different" * 1000).hexdigest()
    assert sha_a != sha_b

    va = stick.write_shift(_single_package_plan(repo_a, "shift-a"), repo_a)
    vb = stick.write_shift(_single_package_plan(repo_b, "shift-b"), repo_b)
    assert va["ready"] and vb["ready"]

    canonical = usb / "pool/main/dup_1.0_amd64.deb"
    collision = usb / f"pool/main/dup_1.0_amd64__{sha_b[:12]}.deb"
    assert canonical.is_file()
    assert collision.is_file()
    assert sha256_file(canonical) == sha_a
    assert sha256_file(collision) == sha_b

    inv = scan_inventory(usb)
    assert inv.deb_count == 2

    # Each shift's order file points at its own digest's file.
    for sid, expected_sha in (("shift-a", sha_a), ("shift-b", sha_b)):
        _verify_order_files(stick, sid)
        manifest = stick.manifest_file(sid, "host-1-host-a.manifest").read_text()
        assert expected_sha in manifest

    # A third shift using repo A reuses the canonical content (no third copy).
    vc = stick.write_shift(_single_package_plan(repo_a, "shift-c"), repo_a)
    assert vc["ready"]
    assert scan_inventory(usb).deb_count == 2
    assert all(p["store_path"] == "pool/main/dup_1.0_amd64.deb" for p in vc["packages"])


# --------------------------------------------------------------------------- #
# Capacity accounting
# --------------------------------------------------------------------------- #
def test_capacity_uses_existing_plus_missing_and_allows_tight_remainder(
    tmp_path, repo
):
    stick = UsbStick(tmp_path / "usb")

    base = solve_plan(repo, budget=3_000_000)
    v1 = stick.write_shift(make_shift(repo, "shift-base", base), repo)
    assert v1["ready"]
    assert v1["accounting"]["existing_deb_bytes"] == 0  # first run starts empty

    # Second shift adds the db-tools closure (db-tools + libicu72); the six
    # base packages are already on the stick.
    combined = solve_plan(
        repo,
        a_wanted=("webapp",),
        b_wanted=("sys-utils", "webapp", "db-tools"),
        budget=3_010_000,
    )
    p2 = make_shift(repo, "shift-add", combined, budget=3_010_000)
    v2 = stick.write_shift(p2, repo)
    assert v2["ready"], v2.get("error")
    acc = v2["accounting"]
    assert acc["existing_deb_bytes"] == 1_010_000
    assert acc["needed_bytes"] == 2_000_000  # db-tools 200k + libicu72 1.8M
    assert acc["projected_bytes"] == 3_010_000
    assert acc["remaining_quota"] == 2_000_000  # remainder exactly the missing set
    assert acc["reused_package_count"] == 5

    # A third shift with a genuinely missing small closure (monitoring +
    # agent-compat, 115 KB new) but a limit below the cumulative projection is
    # rejected at admission and recorded as a failed shift.  Note the stick
    # already holds 3,010,000 B from the first two shifts.
    extra = solve_plan(
        repo,
        a_wanted=("monitoring",),
        b_wanted=("agent-compat",),
        budget=3_100_000,
        a_installed=("libc6", "coreutils"),
        b_installed=("libc6",),
    )
    p3 = make_shift(repo, "shift-over", extra, budget=3_100_000)
    before = {
        p.name: sha256_file(p)
        for p in (stick.shift_dir("shift-base") / "manifests").iterdir()
        if p.is_file()
    }
    v3 = stick.write_shift(p3, repo)
    assert v3["status"] == "failed"
    assert v3["error"]["code"] == "capacity_exceeded"
    assert v3["accounting"]["needed_bytes"] == 115_000
    assert v3["accounting"]["projected_bytes"] == 3_125_000
    assert not (stick.shift_dir("shift-over") / "READY").exists()

    # Old shifts remain fully available and byte-untouched.
    after = {
        p.name: sha256_file(p)
        for p in (stick.shift_dir("shift-base") / "manifests").iterdir()
        if p.is_file()
    }
    assert before == after
    assert stick.manifest_file("shift-base", "host-2-host-b.manifest").is_file()
    assert stick.manifest_file("shift-add", "SHA256SUMS").is_file()
    assert {v["shift_id"] for v in stick.list_views()} == {
        "shift-add",
        "shift-base",
        "shift-over",
    }


def test_retry_ready_old_shift_is_not_downgraded_by_later_shifts(tmp_path, repo):
    # Regression: after a later shift grows the shared stick past an old
    # shift's frozen budget, restart-style retry of the already-ready old
    # shift writes nothing (all packages verified) and must stay ready.
    stick = UsbStick(tmp_path / "usb")
    base = solve_plan(repo, budget=3_000_000)
    v1 = stick.write_shift(make_shift(repo, "old-small", base), repo)
    assert v1["ready"]

    big_plan = solve_plan(
        repo,
        a_wanted=("db-tools",),
        b_wanted=("db-tools",),
        budget=10_000_000,
        a_installed=("libc6", "coreutils"),
        b_installed=("libc6",),
    )
    v2 = stick.write_shift(make_shift(repo, "new-big", big_plan, budget=10_000_000), repo)
    assert v2["ready"]
    total = scan_inventory(stick.root).existing_bytes
    assert total == 3_010_000  # 1,010,000 base + 2,000,000 db-tools closure
    assert total > 3_000_000  # exceeds old-small's frozen limit

    stick2 = UsbStick(tmp_path / "usb")  # simulate process restart
    v1b = stick2.resume_shift("old-small", repo)
    assert v1b["ready"], v1b.get("error")
    state = json.loads((stick2.shift_dir("old-small") / "state.json").read_text())
    assert state["status"] == "ready"
    assert stick2.manifest_file("old-small", "host-1-host-a.manifest").is_file()


def test_inflight_part_files_count_toward_cap(tmp_path, repo):
    usb = tmp_path / "usb"
    stick = UsbStick(usb)
    pmain = usb / "pool" / "main"
    pmain.mkdir(parents=True)
    # A temp file left by another (crashed) writer is "in progress" .deb data.
    (pmain / ".tmp-other-shift-abc123.part").write_bytes(b"x" * 12_345)

    plan = solve_plan(repo, budget=3_000_000)
    view = stick.write_shift(make_shift(repo, "infl", plan), repo)
    assert view["ready"]
    acc = view["accounting"]
    assert acc["inflight_part_bytes"] == 12_345
    assert acc["inflight_part_count"] == 1
    assert acc["projected_bytes"] == 1_010_000 + 12_345


def test_capacity_failure_persists_and_retry_after_cleanup_succeeds(tmp_path, repo):
    usb = tmp_path / "usb"
    stick = UsbStick(usb)
    pmain = usb / "pool" / "main"
    pmain.mkdir(parents=True)
    # Pre-existing unrelated .deb consumes most of the cap.
    big = pmain / "old-large.deb"
    big.write_bytes(b"z" * 2_500_000)

    plan = solve_plan(repo, budget=3_000_000)
    shift = make_shift(repo, "tight", plan)
    view = stick.write_shift(shift, repo)
    assert view["status"] == "failed"
    assert view["error"]["code"] == "capacity_exceeded"
    assert not (stick.shift_dir("tight") / "READY").exists()

    # Operator removes the unrelated deb and retries the SAME frozen shift.
    big.unlink()
    view2 = stick.resume_shift("tight", repo)
    assert view2["ready"], view2.get("error")
    _verify_order_files(stick, "tight")


# --------------------------------------------------------------------------- #
# Frozen plan / mismatch
# --------------------------------------------------------------------------- #
def test_same_shift_id_with_different_plan_is_rejected(tmp_path, repo):
    stick = UsbStick(tmp_path / "usb")
    plan_a = solve_plan(repo, a_wanted=("webapp",), b_wanted=("sys-utils", "webapp"))
    shift_a = make_shift(repo, "fixed-id", plan_a)
    assert stick.write_shift(shift_a, repo)["ready"]

    plan_b = solve_plan(
        repo,
        a_wanted=("monitoring",),
        b_wanted=("agent-compat",),
        budget=10_000_000,
        a_installed=("libc6",),
        b_installed=("libc6",),
    )
    shift_b = make_shift(repo, "fixed-id", plan_b, budget=10_000_000)
    with pytest.raises(ShiftPlanMismatch):
        stick.write_shift(shift_b, repo)

    # Re-submitting the identical original plan is an idempotent resume.
    again = stick.write_shift(shift_a, repo)
    assert again["ready"]
    assert all(p["status"] == "verified" for p in again["packages"])


# --------------------------------------------------------------------------- #
# Interruption / restart / resume / repair
# --------------------------------------------------------------------------- #
def test_interrupted_write_resume_only_copies_missing_and_repairs_bad(
    tmp_path, repo, monkeypatch
):
    usb = tmp_path / "usb"
    stick = UsbStick(usb)
    plan = solve_plan(repo)
    shift = make_shift(repo, "resume-01", plan)

    copy_calls: list[str] = []
    fail_webapp_once = {"armed": True}
    original_copy = UsbStick._copy_verified

    def spy_copy(self, repo_obj, pkg, dest_rel, shift_id):
        copy_calls.append(pkg.name)
        if fail_webapp_once["armed"] and pkg.name == "webapp":
            fail_webapp_once["armed"] = False
            raise OSError(errno.ENOSPC, "simulated USB full mid-write")
        return original_copy(self, repo_obj, pkg, dest_rel, shift_id)

    monkeypatch.setattr(UsbStick, "_copy_verified", spy_copy)

    view = stick.write_shift(shift, repo)
    assert view["status"] == "failed"
    assert view["error"]["code"] == "disk_full"
    states = {p["name"]: p for p in view["packages"]}
    assert states["webapp"]["status"] == "failed"
    assert all(
        p["status"] == "verified" for n, p in states.items() if n != "webapp"
    )
    assert not (stick.shift_dir("resume-01") / "READY").exists()
    assert "webapp" in copy_calls  # failure happened on the last package

    # Simulate a service restart: a brand-new store instance over the same dir.
    stick2 = UsbStick(usb)
    copy_calls.clear()
    view2 = stick2.resume_shift("resume-01", repo)
    assert view2["ready"], view2.get("error")
    # The five verified packages are skipped; only webapp is copied.
    assert copy_calls == ["webapp"]
    _verify_order_files(stick2, "resume-01")

    # Now corrupt the published webapp file in place and resume again: the
    # engine must repair the recorded path, not create a collision copy.
    webapp_state = next(p for p in view2["packages"] if p["name"] == "webapp")
    webapp_path = usb / webapp_state["store_path"]
    good_sha = webapp_state["sha256"]
    raw = webapp_path.read_bytes()
    webapp_path.write_bytes(raw[:-12] + b"0" * 12)
    assert sha256_file(webapp_path) != good_sha

    copy_calls.clear()
    view3 = stick2.resume_shift("resume-01", repo)
    assert view3["ready"], view3.get("error")
    assert copy_calls == ["webapp"]
    assert sha256_file(webapp_path) == good_sha
    assert webapp_state["store_path"] == "pool/main/webapp_1.4.2-1_amd64.deb"
    assert scan_inventory(usb).deb_count == 6  # no extra collision file


def test_resume_unknown_shift_raises(tmp_path, repo):
    stick = UsbStick(tmp_path / "usb")
    with pytest.raises(ShiftNotFound):
        stick.resume_shift("does-not-exist", repo)
