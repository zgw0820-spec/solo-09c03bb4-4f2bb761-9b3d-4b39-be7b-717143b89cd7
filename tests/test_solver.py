"""Tests for the backtracking dependency solver and the two-host space planner."""

import hashlib
from pathlib import Path

import pytest

from app.repo import PackageEntry, Repository, load_repository
from app.solver import (
    HostRequest,
    InstalledPackage,
    SolverError,
    build_plan,
)
from app.dependencies import parse_relations

DEMO_REPO = Path(__file__).resolve().parent.parent / "repo"


def _host(name, wanted, installed=None, arch="amd64", foreign=()):
    return HostRequest(
        name=name,
        architecture=arch,
        foreign_architectures=tuple(foreign),
        installed={p.name: p for p in (installed or [])},
        wanted=tuple(wanted),
    )


def _inst(name, version, provides=None):
    return InstalledPackage(name=name, version=version, provides=provides or {})


@pytest.fixture(scope="module")
def repo():
    return load_repository(DEMO_REPO)


# --------------------------------------------------------------------------- #
def test_demo_repo_checksum_exclusion_is_visible(repo):
    assert repo.find("broken-pkg", "0.1.0-1") is None
    assert len(repo.excluded) == 1


def test_basic_plan_with_dedup_and_install_order(repo):
    a = _host("a", ["webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    b = _host("b", ["sys-utils", "webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    plan = result.plan
    names_a = {e.name for e in plan.host_a.selected.values()}
    names_b = {e.name for e in plan.host_b.selected.values()}
    assert {"webapp", "libcurl4", "libxml2"} <= names_a
    assert "sys-utils" in names_b
    # corrupted first alternative excluded -> libtls2 must have been reselected
    assert "libtls2" in names_b
    assert "broken-pkg" not in names_a | names_b
    # dedup: packages needed by both stored once
    shared = {repo.packages[k].name for k in plan.shared_keys}
    assert "webapp" in shared
    manual_union = sum(repo.packages[k].size for k in plan.union_keys)
    assert plan.union_bytes == manual_union
    assert plan.union_bytes <= 10_000_000


def test_alternative_prefers_feasible_branch(repo):
    # libcurl4: libssl3 (1.2MB) OR libtls2 (140KB). With a tight budget the
    # planner must pick the branch that fits.
    a = _host("a", ["webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    b = _host("b", ["webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    # Minimum feasible union is 890 KB; a libssl3-based branch exceeds 1 MB.
    result = build_plan(repo, a, b, budget=900_000)
    assert result.ok
    names = {repo.packages[k].name for k in result.plan.union_keys}
    assert "libtls2" in names
    assert "libssl3" not in names
    assert result.plan.union_bytes <= 900_000


def test_space_failure_is_distinct_from_dependency_failure(repo):
    a = _host("a", ["webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    b = _host("b", ["webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    result = build_plan(repo, a, b, budget=1000)
    assert not result.ok
    assert result.failures == []
    assert result.space is not None
    assert result.space.smallest_union_bytes > 1000
    assert result.space.budget == 1000


def test_missing_dependency_reports_dependency_failure(repo):
    # Nothing provides libneverexisted; broken-pkg itself was excluded, but
    # db-tools only depends on existing packages. Use a synthetic gap:
    # request db-tools without libc6 installed -> libc6 is not in the index.
    a = _host("a", ["db-tools"], [])
    b = _host("b", ["webapp"], [_inst("libc6", "2.36-9+deb12u3")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert not result.ok
    assert result.space is None
    assert len(result.failures) == 1
    fail = result.failures[0]
    assert fail.host == "a"
    assert "libc6" in fail.relation
    assert "absent" in fail.reason or "constraint" in fail.reason


def test_unknown_requested_package_raises(repo):
    a = _host("a", ["no-such-pkg"], [])
    b = _host("b", [], [])
    with pytest.raises(SolverError):
        build_plan(repo, a, b, budget=1)


def test_installed_version_is_kept_and_constrains_candidates(repo):
    # libcurl4 needs libssl3 (>=3.0.0) | libtls2; pretend an older libssl3 is
    # installed on host A. The solver must not select a repo libssl3 over it;
    # the alternative libtls2 branch keeps the installed package untouched.
    a = _host("a", ["libcurl4"],
              [_inst("libc6", "2.36-9"), _inst("libssl3", "1.0.0")])
    b = _host("b", [], [_inst("libc6", "2.36-9")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    names_a = {e.name for e in result.plan.host_a.selected.values()}
    assert "libssl3" not in names_a  # installed version stays, no .deb fetched
    assert "libtls2" in names_a


def test_version_constraint_against_installed_package(repo):
    # libssl3 requires libc6 (>= 2.36). An older installed libc6 cannot be
    # replaced (no libc6 .deb in index) -> that branch fails; libtls2 needs
    # only (>= 2.34) and works.
    a = _host("a", ["libcurl4"], [_inst("libc6", "2.34-1")])
    b = _host("b", [], [_inst("libc6", "2.34-1")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    names = {e.name for e in result.plan.host_a.selected.values()}
    assert "libtls2" in names
    assert "libssl3" not in names


def test_virtual_provides_satisfies_dependency(repo):
    # monitoring provides metric-agent (= 0.9.1); agent-compat depends on
    # metric-agent (>= 0.9).
    a = _host("a", ["agent-compat"],
              [_inst("libc6", "2.36-9"),
               _inst("monitoring", "0.9.1", provides={"metric-agent": "0.9.1"})])
    b = _host("b", [], [_inst("libc6", "2.36-9")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    names = {e.name for e in result.plan.host_a.selected.values()}
    assert "agent-compat" in names
    assert "monitoring" not in names  # already installed


def test_virtual_provides_from_repo_package(repo):
    # No monitoring installed: selecting agent-compat must pull monitoring in.
    a = _host("a", ["agent-compat"], [_inst("libc6", "2.36-9")])
    b = _host("b", [], [_inst("libc6", "2.36-9")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    names = {e.name for e in result.plan.host_a.selected.values()}
    assert {"agent-compat", "monitoring", "sys-utils", "libtls2"} <= names


def test_wanted_already_installed_is_noop(repo):
    a = _host("a", ["libjson-c5"],
              [_inst("libc6", "2.36-9"), _inst("libjson-c5", "0.16-2")])
    b = _host("b", [], [_inst("libc6", "2.36-9")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    assert result.plan.host_a.selected == {}
    assert result.plan.union_bytes == 0


def test_pre_depends_are_resolved(repo):
    a = _host("a", ["webapp"], [_inst("libc6", "2.36-9")])
    b = _host("b", [], [_inst("libc6", "2.36-9")])
    result = build_plan(repo, a, b, budget=10_000_000)
    assert result.ok
    # webapp Pre-Depends on libc6 which is installed; selection simply works.
    assert "webapp" in {e.name for e in result.plan.host_a.selected.values()}


def test_shared_files_counted_once(repo):
    a = _host("a", ["webapp"], [_inst("libc6", "2.36-9")])
    b = _host("b", ["webapp"], [_inst("libc6", "2.36-9")])
    result = build_plan(repo, a, b, budget=10_000_000)
    plan = result.plan
    sum_separate = plan.host_a.host_bytes + plan.host_b.host_bytes
    assert plan.union_bytes < sum_separate
    assert plan.union_bytes == plan.host_a.host_bytes  # identical selections


def test_architecture_filtering(tmp_path):
    def make(name, arch, depends=""):
        data = name.encode()
        sha = hashlib.sha256(data).hexdigest()
        fn = f"pool/main/{name}_{arch}.deb"
        (tmp_path / fn).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / fn).write_bytes(data)
        return "\n".join([
            f"Package: {name}", "Version: 1.0", f"Architecture: {arch}",
            f"Filename: {fn}", f"Size: {len(data)}", f"SHA256: {sha}",
        ] + ([f"Depends: {depends}"] if depends else []))

    _write = lambda paras: (tmp_path / "Packages").write_text(
        "\n\n".join(paras) + "\n", encoding="utf-8")
    _write([
        make("arm-only", "arm64"),
        make("common", "all", "arm-only"),
        make("native", "amd64"),
    ])
    repo = load_repository(tmp_path)
    # amd64 host without foreign archs cannot use arm64 packages.
    a = _host("a", ["common"], [], arch="amd64")
    b = _host("b", ["native"], [], arch="amd64")
    result = build_plan(repo, a, b, budget=10_000)
    assert not result.ok
    assert result.failures and "arm-only" in result.failures[0].relation

    # With arm64 registered as a foreign architecture it resolves.
    a2 = _host("a2", ["common"], [], arch="amd64", foreign=("arm64",))
    result2 = build_plan(repo, a2, b, budget=10_000)
    assert result2.ok
    assert "arm-only" in {e.name for e in result2.plan.host_a.selected.values()}


def test_arch_restriction_in_dependency_blocks_group(tmp_path):
    data = b"x" * 10
    sha = hashlib.sha256(data).hexdigest()
    fn = "pool/main/x_1.0_amd64.deb"
    (tmp_path / fn).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / fn).write_bytes(data)
    (tmp_path / "Packages").write_text(
        "Package: x\nVersion: 1.0\nArchitecture: amd64\n"
        f"Filename: {fn}\nSize: 10\nSHA256: {sha}\n"
        "Depends: thing [arm64]\n", encoding="utf-8")
    repo = load_repository(tmp_path)
    a = _host("a", ["x"], [], arch="amd64")
    b = _host("b", [], [])
    result = build_plan(repo, a, b, budget=10_000)
    assert result.ok  # whole alternative group disabled on amd64
