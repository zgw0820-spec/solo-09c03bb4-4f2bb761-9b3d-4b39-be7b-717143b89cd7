"""Dependency solver and USB-space planner for two offline hosts.

Strategy
--------
1. Each host is solved independently with a backtracking resolver that keeps
   already-installed packages at their current versions and pulls in .deb
   packages from the index to satisfy every Depends/Pre-Depends relation
   (conjunctions and ``|`` alternatives, including virtual Provides).
2. Every feasible selection per host is enumerated; the two hosts share the
   USB stick, so the planner searches for a pair whose *union* fits the
   byte budget (a .deb present for both hosts is stored only once).
3. Failures are classified as dependency problems (no feasible selection)
   or space problems (feasible selections exist but none fits together).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .dependencies import DependencyGroup, Relation
from .repo import PackageEntry, Repository
from .version import compare_versions, satisfies_relation

# Backtracking guards so a pathological index cannot hang the service.
_MAX_NODES = 200_000
_MAX_SOLUTIONS = 200


@dataclass
class InstalledPackage:
    name: str
    version: str
    architecture: str = "amd64"
    # Packages the host already provides (virtual names, versioned or not).
    provides: dict[str, str | None] = field(default_factory=dict)


@dataclass
class HostRequest:
    name: str
    architecture: str
    foreign_architectures: tuple[str, ...]
    installed: dict[str, InstalledPackage]
    wanted: tuple[str, ...]


@dataclass
class HostSolution:
    host: str
    selected: dict[str, PackageEntry]  # name -> chosen repo entry
    host_bytes: int  # sum of sizes before dedup across hosts

    @property
    def keys(self) -> frozenset[tuple[str, str]]:
        return frozenset(e.key for e in self.selected.values())


@dataclass
class Plan:
    host_a: HostSolution
    host_b: HostSolution
    union_keys: frozenset[tuple[str, str]]
    union_bytes: int
    budget: int
    shared_keys: frozenset[tuple[str, str]]


@dataclass
class DependencyFailure:
    host: str
    package: str  # the package whose relation could not be satisfied
    relation: str  # rendered relation text
    reason: str


@dataclass
class SolveResult:
    ok: bool
    plan: Optional[Plan] = None
    failures: list[DependencyFailure] = field(default_factory=list)
    space: Optional[SpaceDiagnosis] = None
    # Every feasible selection found per host (useful for diagnostics/UI).
    options: dict[str, list[HostSolution]] = field(default_factory=dict)


@dataclass
class SpaceDiagnosis:
    budget: int
    smallest_union_bytes: int
    per_host_min_bytes: dict[str, int]


class SolverError(Exception):
    """User-facing input error (unknown package, bad version, ...)."""


# --------------------------------------------------------------------------- #
# Relation matching
# --------------------------------------------------------------------------- #
def _relation_text(rel: Relation) -> str:
    s = rel.name
    if rel.op:
        s += f" ({rel.op} {rel.version})"
    return s


def _arch_compatible(entry: PackageEntry, req: HostRequest) -> bool:
    if entry.architecture == "all":
        return True
    if entry.architecture == req.architecture:
        return True
    return entry.architecture in req.foreign_architectures


def _provided_by(
    name: str,
    op: str | None,
    target: str | None,
    req: HostRequest,
    selected: dict[str, PackageEntry],
) -> Optional[str]:
    """Return a provider package name if *name* is already satisfiable."""
    inst = req.installed.get(name)
    if inst is not None and satisfies_relation(inst.version, op, target):
        return inst.name
    chosen = selected.get(name)
    if chosen is not None and satisfies_relation(chosen.version, op, target):
        return chosen.name
    # Virtual packages provided by installed packages.
    for inst_pkg in req.installed.values():
        provided = inst_pkg.provides.get(name)
        if provided is not None and (
            not op or (provided is not None and satisfies_relation(provided, op, target))
        ):
            return inst_pkg.name
    # Virtual packages provided by selected .deb packages.
    for entry in selected.values():
        provided = entry.provides.get(name)
        if provided is not None and (
            not op or (provided is not None and satisfies_relation(provided, op, target))
        ):
            return entry.name
    return None


def _candidate_providers(
    rel: Relation, repo: Repository, req: HostRequest
) -> list[PackageEntry]:
    """Repo entries that can satisfy *rel* (real package or virtual provide)."""
    out: list[PackageEntry] = []
    seen: set[tuple[str, str]] = set()
    for entry in repo.candidate_versions(rel.name):
        if not _arch_compatible(entry, req):
            continue
        if satisfies_relation(entry.version, rel.op, rel.version):
            if entry.key not in seen:
                seen.add(entry.key)
                out.append(entry)
    for entry, provided_version in repo.provides.get(rel.name, ()):
        if entry.key in seen or not _arch_compatible(entry, req):
            continue
        # Versioned dependencies against a virtual package require a
        # versioned Provides (dpkg rules).
        if rel.op and (provided_version is None or not
                       satisfies_relation(provided_version, rel.op, rel.version)):
            continue
        seen.add(entry.key)
        out.append(entry)
    # Prefer the newest candidate first.
    from functools import cmp_to_key

    out.sort(key=cmp_to_key(
        lambda x, y: compare_versions(x.version, y.version)
    ), reverse=True)
    return out


# --------------------------------------------------------------------------- #
# Per-host backtracking resolver
# --------------------------------------------------------------------------- #
class _HostResolver:
    def __init__(self, repo: Repository, req: HostRequest):
        self.repo = repo
        self.req = req
        self.solutions: list[dict[str, PackageEntry]] = []
        self.nodes = 0
        self.failure: Optional[DependencyFailure] = None

    def solve(self) -> tuple[list[dict[str, PackageEntry]], Optional[DependencyFailure]]:
        selected: dict[str, PackageEntry] = {}
        queue: list[tuple[str, DependencyGroup, str]] = []
        for wanted in self.req.wanted:
            queue.append(("<request>", DependencyGroup(
                (Relation(name=wanted),),
            ), wanted))
        self._backtrack(queue, selected)
        if not self.solutions and self.failure is None:
            self.failure = DependencyFailure(
                self.req.name, "<request>", ",".join(self.req.wanted),
                "no solution found",
            )
        return self.solutions, self.failure

    def _backtrack(
        self,
        queue: list[tuple[str, DependencyGroup, str]],
        selected: dict[str, PackageEntry],
    ) -> None:
        if len(self.solutions) >= _MAX_SOLUTIONS or self.nodes >= _MAX_NODES:
            return
        self.nodes += 1

        if not queue:
            # Deduplicate identical selections reached via different orders.
            signature = frozenset(selected)
            if all(frozenset(s) != signature for s in self.solutions):
                self.solutions.append(dict(selected))
            return

        parent, group, context = queue[0]
        rest = queue[1:]

        # Filter alternatives by architecture restrictions.
        active = tuple(
            alt for alt in group.alternatives
            if alt.applies_on_arch(self.req.architecture,
                                   frozenset(self.req.foreign_architectures))
        )
        if not active:
            # Whole group disabled by arch restrictions -> nothing to do.
            self._backtrack(rest, selected)
            return

        progress = False
        for alt in active:
            provider = _provided_by(
                alt.name, alt.op, alt.version, self.req, selected
            )
            if provider is not None:
                # :any is arch-independent and any provider qualifies;
                # unqualified / :native resolve to the package itself; an
                # explicit :arch qualifier needs the real same-named package.
                if alt.arch_qualifier in (None, "any", "native") or provider == alt.name:
                    self._backtrack(rest, selected)
                    progress = True
                    continue

            candidates = _candidate_providers(alt, self.repo, self.req)
            if not candidates:
                if self.failure is None:
                    self.failure = DependencyFailure(
                        self.req.name,
                        parent,
                        _relation_text(alt),
                        self._missing_reason(alt),
                    )
                continue

            for entry in candidates:
                # Same-named installed package must keep its original version.
                installed = self.req.installed.get(entry.name)
                if installed is not None and installed.version != entry.version:
                    continue
                existing = selected.get(entry.name)
                if existing is not None:
                    if existing.key == entry.key:
                        self._backtrack(rest, selected)
                        progress = True
                    continue

                new_deps = [
                    (entry.name, grp, entry.name)
                    for grp in (*entry.pre_depends, *entry.depends)
                ]
                selected[entry.name] = entry
                self._backtrack(new_deps + rest, selected)
                del selected[entry.name]
                progress = True

        if not progress and self.failure is None:
            self.failure = DependencyFailure(
                self.req.name, parent,
                " | ".join(_relation_text(a) for a in active),
                "no alternative could be satisfied",
            )

    def _missing_reason(self, alt: Relation) -> str:
        if self.req.installed.get(alt.name) is not None:
            inst = self.req.installed[alt.name]
            return (
                f"installed version {inst.version} does not satisfy "
                f"{_relation_text(alt)} and no candidate .deb is available"
            )
        if self.repo.candidate_versions(alt.name):
            return "indexed versions fail the architecture or version constraint"
        if self.repo.provides.get(alt.name):
            return "only virtual providers exist and none meets the constraint"
        return "package (or a provider) is absent from the index"


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def _to_host_solutions(
    req: HostRequest, selections: list[dict[str, PackageEntry]]
) -> list[HostSolution]:
    result = []
    for selected in selections:
        result.append(
            HostSolution(
                host=req.name,
                selected=dict(sorted(selected.items())),
                host_bytes=sum(e.size for e in selected.values()),
            )
        )
    result.sort(key=lambda s: (s.host_bytes, len(s.selected)))
    return result


def build_plan(
    repo: Repository,
    req_a: HostRequest,
    req_b: HostRequest,
    budget: int,
) -> SolveResult:
    if budget < 0:
        raise SolverError("USB budget must be a non-negative integer")
    for req in (req_a, req_b):
        for wanted in req.wanted:
            if wanted in req.installed:
                inst = req.installed[wanted]
                # Requested but already installed -> nothing to fetch.
                continue
            if not repo.candidate_versions(wanted) and wanted not in repo.provides:
                raise SolverError(
                    f"requested package {wanted!r} for host {req.name!r} "
                    "is not in the index"
                )

    all_options: dict[str, list[HostSolution]] = {}
    failures: list[DependencyFailure] = []
    for req in (req_a, req_b):
        resolver = _HostResolver(repo, req)
        selections, failure = resolver.solve()
        if not selections:
            assert failure is not None
            failures.append(failure)
            continue
        all_options[req.name] = _to_host_solutions(req, selections)

    if failures:
        return SolveResult(ok=False, failures=failures, options=all_options)

    opts_a = all_options[req_a.name]
    opts_b = all_options[req_b.name]
    best: Optional[Plan] = None
    smallest_union = None
    for sa in opts_a:
        for sb in opts_b:
            union = sa.keys | sb.keys
            union_bytes = sum(
                repo.packages[k].size for k in union
            )
            if smallest_union is None or union_bytes < smallest_union:
                smallest_union = union_bytes
            if union_bytes <= budget and (best is None or union_bytes < best.union_bytes):
                best = Plan(
                    host_a=sa,
                    host_b=sb,
                    union_keys=union,
                    union_bytes=union_bytes,
                    budget=budget,
                    shared_keys=sa.keys & sb.keys,
                )

    if best is not None:
        return SolveResult(ok=True, plan=best, options=all_options)

    diagnosis = SpaceDiagnosis(
        budget=budget,
        smallest_union_bytes=smallest_union or 0,
        per_host_min_bytes={
            req_a.name: opts_a[0].host_bytes,
            req_b.name: opts_b[0].host_bytes,
        },
    )
    return SolveResult(ok=False, space=diagnosis, options=all_options)
