"""FastAPI application: offline .deb planning page and bundle download."""

from __future__ import annotations

import io
import os
from dataclasses import asdict
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .packaging import build_bundle_zip
from .repo import Repository, load_repository
from .solver import (
    HostRequest,
    InstalledPackage,
    SolveResult,
    SolverError,
    build_plan,
)
from .version import parse_version

REPO_ROOT = os.environ.get("DEB_REPO_ROOT", "/data")
INDEX_NAME = os.environ.get("DEB_INDEX_NAME", "Packages")

app = FastAPI(title="Offline .deb Planner", version="1.0.0")

_repo: Optional[Repository] = None


def get_repo() -> Repository:
    global _repo
    if _repo is None:
        _repo = load_repository(REPO_ROOT, INDEX_NAME)
    return _repo


# --------------------------------------------------------------------------- #
# Request / response schemas
# --------------------------------------------------------------------------- #
class InstalledItem(BaseModel):
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    architecture: str = "amd64"
    provides: dict[str, Optional[str]] = Field(default_factory=dict)

    @field_validator("version")
    @classmethod
    def _valid_version(cls, v: str) -> str:
        parse_version(v)  # raises on garbage input
        return v


class HostInput(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    architecture: str = "amd64"
    foreign_architectures: list[str] = Field(default_factory=list)
    installed: list[InstalledItem] = Field(default_factory=list)
    wanted: list[str] = Field(default_factory=list)


class PlanRequest(BaseModel):
    host_a: HostInput
    host_b: HostInput
    usb_bytes: int = Field(ge=0)


class ExcludedView(BaseModel):
    name: str
    version: str
    filename: str
    reason: str


class PackageView(BaseModel):
    name: str
    version: str
    architecture: str
    filename: str
    size: int
    sha256: str
    depends: list[str]
    pre_depends: list[str]
    provides: dict[str, Optional[str]]


def _host_request(data: HostInput) -> HostRequest:
    installed = {
        item.name: InstalledPackage(
            name=item.name,
            version=item.version,
            architecture=item.architecture,
            provides={k: v for k, v in item.provides.items()},
        )
        for item in data.installed
    }
    return HostRequest(
        name=data.name,
        architecture=data.architecture,
        foreign_architectures=tuple(data.foreign_architectures),
        installed=installed,
        wanted=tuple(dict.fromkeys(data.wanted)),  # de-duplicate, keep order
    )


def _serialize_result(result: SolveResult) -> dict:
    payload: dict = {"ok": result.ok}
    if result.plan is not None:
        plan = result.plan
        repo = get_repo()
        payload["plan"] = {
            "budget": plan.budget,
            "union_bytes": plan.union_bytes,
            "union_packages": [
                _pkg_view(repo.packages[k]).model_dump()
                for k in sorted(plan.union_keys)
            ],
            "shared_packages": [
                f"{name} {repo.packages[key].version}"
                for name, key in sorted(
                    ((repo.packages[k].name, k) for k in plan.shared_keys)
                )
            ],
            "hosts": [
                _host_payload(plan.host_a),
                _host_payload(plan.host_b),
            ],
        }
    if result.failures:
        payload["dependency_failures"] = [asdict(f) for f in result.failures]
    if result.space is not None:
        payload["space_failure"] = asdict(result.space)
    return payload


def _host_payload(solution) -> dict:
    repo = get_repo()
    from .packaging import install_order

    order = install_order(solution, repo)
    return {
        "host": solution.host,
        "host_bytes": solution.host_bytes,
        "package_count": len(solution.selected),
        "install_order": [_pkg_view(e).model_dump() for e in order],
    }


def _pkg_view(entry) -> PackageView:
    return PackageView(
        name=entry.name,
        version=entry.version,
        architecture=entry.architecture,
        filename=entry.filename,
        size=entry.size,
        sha256=entry.sha256,
        depends=[
            " | ".join(
                (f"{a.name} ({a.op} {a.version})" if a.op else a.name)
                for a in group.alternatives
            )
            for group in entry.depends
        ],
        pre_depends=[
            " | ".join(
                (f"{a.name} ({a.op} {a.version})" if a.op else a.name)
                for a in group.alternatives
            )
            for group in entry.pre_depends
        ],
        provides=dict(entry.provides),
    )


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
@app.get("/api/health")
def health() -> dict:
    repo = get_repo()
    return {
        "status": "ok",
        "package_count": len(repo.packages),
        "excluded_count": len(repo.excluded),
    }


@app.get("/api/repository")
def repository_view() -> dict:
    repo = get_repo()
    return {
        "root": str(repo.root),
        "packages": [
            _pkg_view(entry).model_dump()
            for entry in sorted(repo.packages.values(), key=lambda e: (e.name, e.version))
        ],
        "excluded": [ExcludedView(**asdict(e)).model_dump() for e in repo.excluded],
    }


@app.post("/api/plan")
def plan_endpoint(req: PlanRequest) -> dict:
    repo = get_repo()
    try:
        result = build_plan(
            repo,
            _host_request(req.host_a),
            _host_request(req.host_b),
            req.usb_bytes,
        )
    except SolverError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_result(result)


@app.post("/api/download")
def download_endpoint(req: PlanRequest) -> Response:
    repo = get_repo()
    try:
        result = build_plan(
            repo,
            _host_request(req.host_a),
            _host_request(req.host_b),
            req.usb_bytes,
        )
    except SolverError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not result.ok or result.plan is None:
        # No download is offered without a feasible plan.
        raise HTTPException(
            status_code=409,
            detail="no feasible plan: fix dependency or space problems first",
        )

    payload, stats = build_bundle_zip(
        result.plan,
        repo,
        (req.host_a.name, req.host_b.name),
    )
    headers = {
        "Content-Disposition": (
            'attachment; filename="offline-deb-bundle.zip"'
        ),
        "X-Bundle-Deb-Count": str(stats.deb_count),
        "X-Bundle-Uncompressed-Bytes": str(stats.uncompressed_bytes),
    }
    return Response(
        content=payload,
        media_type="application/zip",
        headers=headers,
    )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    with open(os.path.join(static_dir, "index.html"), encoding="utf-8") as fh:
        return HTMLResponse(fh.read())


# Easier local debugging of static assets (page itself is served at /).
app.mount("/static", StaticFiles(
    directory=os.path.join(os.path.dirname(__file__), "static")), name="static")
