"""FastAPI application: offline .deb planning page, ZIP download and USB
shift-archive writing."""

from __future__ import annotations

import io
import os
from dataclasses import asdict
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import usbwrite
from .packaging import build_bundle_zip
from .repo import Repository, load_repository
from .solver import (
    HostRequest,
    InstalledPackage,
    SolveResult,
    SolverError,
    build_plan,
)
from .usbwrite import (
    BadManifestName,
    ManifestNotFound,
    ManifestNotReady,
    ShiftNotFound,
    ShiftPlanMismatch,
    UsbWriteBusy,
    build_shift_plan,
    get_usb_store,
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


class UsbWriteRequest(PlanRequest):
    """Same planning payload as /api/plan plus the shift (班次) id."""

    shift_id: str = Field(min_length=1, max_length=64)

    @field_validator("shift_id")
    @classmethod
    def _valid_shift_id(cls, v: str) -> str:
        try:
            return usbwrite.validate_shift_id(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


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


# --------------------------------------------------------------------------- #
# USB stick shift archive (写盘留档)
# --------------------------------------------------------------------------- #
def _solve_for_write(req: PlanRequest):
    """Solve the page payload; raise the same HTTP errors as /api/plan."""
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
        # No feasible 方案 -> nothing authoritative to write.
        raise HTTPException(
            status_code=409,
            detail={
                "message": "当前表单没有可行方案，不能写盘；请先在页面上得到可行方案",
                "plan": _serialize_result(result),
            },
        )
    return repo, result.plan


@app.get("/api/usb/status")
def usb_status() -> dict:
    """Stick root, disk/free space, cumulative .deb accounting and shifts."""
    return get_usb_store().status_view()


@app.get("/api/usb/shifts")
def usb_list_shifts() -> dict:
    return {"shifts": get_usb_store().list_views()}


@app.get("/api/usb/shifts/{shift_id}")
def usb_get_shift(shift_id: str) -> dict:
    try:
        return get_usb_store().get_view(shift_id)
    except ShiftNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/usb/write")
def usb_write(req: UsbWriteRequest) -> dict:
    """Write the page's resolved plan for one shift to the mounted USB dir.

    The write is resumable and idempotent for the same frozen plan; stick-side
    failures (capacity / full disk / checksum) are persisted on the shift
    record and returned with ``status="failed"`` so the UI can offer retry.
    """
    repo, plan = _solve_for_write(req)
    request_dump = req.model_dump(exclude={"shift_id"})
    shift_plan = build_shift_plan(req.shift_id, request_dump, plan, repo)
    store = get_usb_store()
    try:
        return store.write_shift(shift_plan, repo)
    except ShiftPlanMismatch as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UsbWriteBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=f"写盘请求无效: {exc}") from exc


@app.post("/api/usb/shifts/{shift_id}/retry")
def usb_retry_shift(shift_id: str) -> dict:
    """Resume a started shift using its frozen original plan."""
    store = get_usb_store()
    try:
        return store.resume_shift(shift_id, get_repo())
    except ShiftNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except UsbWriteBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/usb/shifts/{shift_id}/verify")
def usb_verify_shift(shift_id: str) -> dict:
    """Re-hash every package of a shift against the files on the stick."""
    try:
        return get_usb_store().verify_shift(shift_id)
    except ShiftNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/usb/shifts/{shift_id}/manifests")
def usb_manifest_index(shift_id: str) -> dict:
    store = get_usb_store()
    try:
        view = store.get_view(shift_id)
    except ShiftNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    base = f"/api/usb/shifts/{shift_id}/manifests"
    return {
        "shift_id": shift_id,
        "ready": view["ready"],
        "files": [
            {"name": name, "url": f"{base}/{name}"}
            for name in view["manifest_files"]
        ],
    }


@app.get("/api/usb/shifts/{shift_id}/manifests/{filename}")
def usb_manifest_file(shift_id: str, filename: str) -> PlainTextResponse:
    store = get_usb_store()
    try:
        path = store.manifest_file(shift_id, filename)
    except ShiftNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ManifestNotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BadManifestName as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ManifestNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return PlainTextResponse(
        path.read_text(encoding="utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    with open(os.path.join(static_dir, "index.html"), encoding="utf-8") as fh:
        return HTMLResponse(fh.read())


# Easier local debugging of static assets (page itself is served at /).
app.mount("/static", StaticFiles(
    directory=os.path.join(os.path.dirname(__file__), "static")), name="static")
