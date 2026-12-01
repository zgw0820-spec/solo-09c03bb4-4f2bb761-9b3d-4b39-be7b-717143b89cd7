"""Write shift packing sets to a mounted USB (ext4) directory.

One USB stick carries packing lists for many *shifts* (班次).  The on-disk
layout is::

    <usb-root>/                         # DEB_USB_ROOT (mounted ext4 stick)
      USB-STICK.json                    # stick metadata
      .write.lock                       # cross-request write lock (flock)
      pool/
        .content-index.json             # sha256 -> stored path index
        main/
          <original-deb-filename>       # human-named .deb (canonical)
          <name>__<sha12>.deb           # same name, different digest -> coexist
          .tmp-<shift>-<sha>-*.part     # in-flight copies (counted as used)
      shifts/
        <shift-id>/
          shift.json                    # FROZEN original plan + request
          state.json                    # per-package write/verify progress
          READY                         # commit marker (two manifests appear together)
          manifests/                    # published atomically only after all checks
            host-1-<host>.manifest
            host-1-<host>.install-order.txt
            host-2-<host>.manifest
            host-2-<host>.install-order.txt
            SHA256SUMS
            README.txt

Guarantees implemented here
---------------------------
* Every copied .deb is streamed through a SHA-256 hasher and only renamed
  into the pool after the digest matches the index; files already on the stick
  are hash-checked before reuse.
* Identical content (same SHA-256) is stored once, regardless of shift or
  file name; the pool index deduplicates by digest.
* Same file name with different digest is kept as a separate
  ``<stem>__<sha12>.deb`` file, so both coexist.
* Capacity accounting is cumulative over the stick: every ``*.deb`` already
  on the stick plus every ``*.part`` currently being written plus only the
  *missing* bytes of the new plan count against the byte limit filled in the
  web form.  Packages already verified on the stick need no new quota, so a
  remainder large enough for the missing packages is sufficient.
* A shift directory is never touched by another shift; old shifts keep their
  READY marker and manifests while a new shift writes, fails or is resumed.
* The two host manifests are published only after every package required by
  both hosts has passed verification; the ``READY`` marker is the commit
  point.
* ``shift.json`` freezes the original plan.  Re-submitting the same shift id
  with a different resolved plan is rejected; retry/resume only copies
  packages that are missing or fail hash verification.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .packaging import install_order
from .repo import Repository

# --------------------------------------------------------------------------- #
# Constants / exceptions
# --------------------------------------------------------------------------- #
USB_ROOT_ENV = "DEB_USB_ROOT"
DEFAULT_USB_ROOT = "/usb"

SCHEMA_VERSION = 1

# Shift ids are directory names and URL path segments: letters (incl. CJK),
# digits, dot, underscore and hyphen; must start with a word character.
SHIFT_ID_RE = re.compile(r"^[\w][\w.\-]*$", re.UNICODE)

# Names of files we serve from a published manifest directory.
MANIFEST_NAME_RE = re.compile(
    r"^host-\d+-[A-Za-z0-9._-]+\.(?:manifest|install-order\.txt)$"
    r"|^SHA256SUMS$|^README\.txt$"
)

READY_NAME = "READY"
SHIFT_FILE = "shift.json"
STATE_FILE = "state.json"
MANIFEST_DIR = "manifests"
POOL_DIR = Path("pool")
POOL_MAIN_DIR = Path("pool/main")
CONTENT_INDEX = Path("pool/.content-index.json")
STICK_META = "USB-STICK.json"
LOCK_FILE = ".write.lock"
TEMP_PREFIX = ".tmp-"
TEMP_SUFFIX = ".part"


class UsbWriteError(Exception):
    """Base class for USB-write business errors."""

    code = "usb_write_error"


class ShiftNotFound(UsbWriteError):
    code = "shift_not_found"


class ShiftPlanMismatch(UsbWriteError):
    """A started shift may only be written with its original plan."""

    code = "plan_mismatch"


class UsbWriteBusy(UsbWriteError):
    """Another write holds the stick lock."""

    code = "write_in_progress"


class ManifestNotReady(UsbWriteError):
    code = "manifests_not_ready"


class BadManifestName(UsbWriteError):
    code = "bad_manifest_name"


class ManifestNotFound(UsbWriteError):
    code = "manifest_not_found"


class PackageVerifyError(UsbWriteError):
    code = "verify_failed"


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def atomic_write_json(path: Path, obj: Any) -> None:
    """JSON write via temp file + atomic rename (durable on local ext4)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def fsync_directory(path: Path) -> None:
    """Best-effort fsync of a directory so renames survive a power loss."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def safe_host_label(name: str) -> str:
    """Make a host name safe for use in manifest file names."""
    label = re.sub(r"[^A-Za-z0-9._\-]+", "_", (name or "").strip())
    label = label.strip("._-") or "host"
    return label[:40] or "host"


def pkg_key(name: str, version: str) -> str:
    """Stable map key for one (package name, version) selection."""
    return f"{name}\x00{version}"


def validate_shift_id(shift_id: str) -> str:
    if not isinstance(shift_id, str) or not SHIFT_ID_RE.match(shift_id):
        raise ValueError(
            "班次编号只能包含字母（含中文）、数字、点、下划线和连字符，"
            "且须以字母/数字/下划线开头，长度不超过 64"
        )
    if len(shift_id) > 64:
        raise ValueError("班次编号最长 64 个字符")
    return shift_id


# --------------------------------------------------------------------------- #
# Frozen plan + mutable state models
# --------------------------------------------------------------------------- #
@dataclass
class ShiftPackage:
    name: str
    version: str
    architecture: str
    source_filename: str  # path relative to the SOURCE repository root
    size: int
    sha256: str

    def key(self) -> list[str]:
        return [self.name, self.version]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ShiftPackage":
        return cls(
            name=d["name"],
            version=d["version"],
            architecture=d.get("architecture", "amd64"),
            source_filename=d["source_filename"],
            size=int(d["size"]),
            sha256=d["sha256"],
        )


@dataclass
class ShiftHost:
    index: int  # 1 or 2
    name: str
    order_keys: list[list[str]]  # [name, version] in install order

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ShiftHost":
        return cls(
            index=int(d["index"]),
            name=d["name"],
            order_keys=[list(k) for k in d.get("order_keys", [])],
        )


@dataclass
class ShiftPlan:
    """The immutable original plan of one shift (frozen to shift.json)."""

    shift_id: str
    budget: int  # usb_bytes filled on the web page (stick byte cap)
    created_at: str
    request: dict[str, Any]  # exact PlanRequest payload, for audit
    hosts: list[ShiftHost]
    packages: list[ShiftPackage]  # union of both hosts' packages

    def fingerprint(self) -> str:
        """Stable identity of the resolved packing plan (not the shift id)."""
        identity = {
            "budget": self.budget,
            "hosts": [
                [h.index, h.name, [list(k) for k in h.order_keys]]
                for h in self.hosts
            ],
            "packages": sorted(
                [p.name, p.version, p.sha256, p.size] for p in self.packages
            ),
        }
        blob = json.dumps(
            identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def pkg(self, name: str, version: str) -> ShiftPackage:
        for p in self.packages:
            if p.name == name and p.version == version:
                return p
        raise KeyError(f"package {name} {version} not in frozen shift plan")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "shift_id": self.shift_id,
            "budget": self.budget,
            "created_at": self.created_at,
            "fingerprint": self.fingerprint(),
            "request": self.request,
            "hosts": [h.to_dict() for h in self.hosts],
            "packages": [p.to_dict() for p in self.packages],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ShiftPlan":
        return cls(
            shift_id=d["shift_id"],
            budget=int(d["budget"]),
            created_at=d.get("created_at", ""),
            request=d.get("request", {}),
            hosts=[ShiftHost.from_dict(h) for h in d.get("hosts", [])],
            packages=[ShiftPackage.from_dict(p) for p in d.get("packages", [])],
        )


@dataclass
class PkgState:
    name: str
    version: str
    sha256: str
    size: int
    store_path: Optional[str] = None  # root-relative path on the stick
    status: str = "pending"  # pending | verified | failed
    attempts: int = 0
    last_error: Optional[str] = None

    def key(self) -> str:
        return f"{self.name}\x00{self.version}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PkgState":
        fields = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in fields})


@dataclass
class ShiftState:
    shift_id: str
    status: str = "writing"  # writing | ready | failed
    started_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    ready_at: Optional[str] = None
    error: Optional[dict[str, Any]] = None
    accounting: dict[str, Any] = field(default_factory=dict)
    packages: list[PkgState] = field(default_factory=list)
    manifests_published: bool = False

    @classmethod
    def new(cls, plan: ShiftPlan) -> "ShiftState":
        return cls(
            shift_id=plan.shift_id,
            status="writing",
            started_at=now_iso(),
            updated_at=now_iso(),
            packages=[
                PkgState(
                    name=p.name, version=p.version, sha256=p.sha256, size=p.size
                )
                for p in plan.packages
            ],
        )

    def pkg_map(self) -> dict[str, PkgState]:
        return {p.key(): p for p in self.packages}

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_id": self.shift_id,
            "status": self.status,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "ready_at": self.ready_at,
            "error": self.error,
            "accounting": self.accounting,
            "manifests_published": self.manifests_published,
            "packages": [p.to_dict() for p in self.packages],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ShiftState":
        return cls(
            shift_id=d["shift_id"],
            status=d.get("status", "writing"),
            started_at=d.get("started_at", ""),
            updated_at=d.get("updated_at", ""),
            ready_at=d.get("ready_at"),
            error=d.get("error"),
            accounting=d.get("accounting", {}) or {},
            manifests_published=bool(d.get("manifests_published", False)),
            packages=[PkgState.from_dict(p) for p in d.get("packages", [])],
        )


def build_shift_plan(
    shift_id: str,
    request_dump: dict[str, Any],
    plan: Any,  # solver.Plan
    repo: Repository,
) -> ShiftPlan:
    """Convert a solved :class:`~app.solver.Plan` into a frozen shift plan."""
    packages = [
        ShiftPackage(
            name=repo.packages[key].name,
            version=repo.packages[key].version,
            architecture=repo.packages[key].architecture,
            source_filename=repo.packages[key].filename,
            size=repo.packages[key].size,
            sha256=repo.packages[key].sha256,
        )
        for key in sorted(plan.union_keys)
    ]
    hosts: list[ShiftHost] = []
    for index, solution in enumerate((plan.host_a, plan.host_b), start=1):
        order = install_order(solution, repo)
        hosts.append(
            ShiftHost(
                index=index,
                name=solution.host,
                order_keys=[[e.name, e.version] for e in order],
            )
        )
    return ShiftPlan(
        shift_id=validate_shift_id(shift_id),
        budget=int(plan.budget),
        created_at=now_iso(),
        request=request_dump,
        hosts=hosts,
        packages=packages,
    )


# --------------------------------------------------------------------------- #
# Stick inventory
# --------------------------------------------------------------------------- #
@dataclass
class Inventory:
    deb_files: list[tuple[str, int]]  # root-relative posix path, size
    part_files: list[tuple[str, int]]

    @property
    def existing_bytes(self) -> int:
        return sum(size for _, size in self.deb_files)

    @property
    def inflight_bytes(self) -> int:
        return sum(size for _, size in self.part_files)

    @property
    def deb_count(self) -> int:
        return len(self.deb_files)

    @property
    def part_count(self) -> int:
        return len(self.part_files)

    def to_dict(self) -> dict[str, Any]:
        return {
            "deb_count": self.deb_count,
            "deb_bytes": self.existing_bytes,
            "part_count": self.part_count,
            "part_bytes": self.inflight_bytes,
        }


def scan_inventory(root: Path) -> Inventory:
    """Count every ``*.deb`` already on the stick and every ``*.part`` write.

    The whole mounted directory is scanned (not only ``pool/``) so debs an
    operator placed manually on the stick also count toward the cap.
    """
    deb_files: list[tuple[str, int]] = []
    part_files: list[tuple[str, int]] = []
    if not root.is_dir():
        return Inventory(deb_files, part_files)
    for dirpath, dirnames, filenames in os.walk(root):
        # Never descend into the lock/temp plumbing as a package source.
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            rel = path.relative_to(root).as_posix()
            if name.endswith(".deb"):
                deb_files.append((rel, size))
            elif name.endswith(TEMP_SUFFIX):
                part_files.append((rel, size))
    return Inventory(deb_files, part_files)


# --------------------------------------------------------------------------- #
# The USB stick store
# --------------------------------------------------------------------------- #
class UsbStick:
    """Read/write/resume the shift archive on one mounted USB directory."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    # -- layout / locking ---------------------------------------------------- #
    def ensure_layout(self) -> None:
        (self.root / POOL_MAIN_DIR).mkdir(parents=True, exist_ok=True)
        (self.root / "shifts").mkdir(parents=True, exist_ok=True)
        meta = self.root / STICK_META
        if not meta.exists():
            atomic_write_json(
                meta,
                {
                    "schema": SCHEMA_VERSION,
                    "kind": "offline-deb-shift-stick",
                    "created_at": now_iso(),
                    "layout": "pool/main debs + shifts/<shift-id> manifests",
                },
            )

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        lock_fh = open(self.root / LOCK_FILE, "w", encoding="utf-8")
        try:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise UsbWriteBusy(
                        "该 U 盘目录上已有写盘任务在进行，请等待或稍后重试"
                    ) from exc
                raise
            yield
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()

    # -- persistence paths -------------------------------------------------- #
    def shift_dir(self, shift_id: str) -> Path:
        validate_shift_id(shift_id)
        return self.root / "shifts" / shift_id

    def _shift_file(self, shift_id: str) -> Path:
        return self.shift_dir(shift_id) / SHIFT_FILE

    def _state_file(self, shift_id: str) -> Path:
        return self.shift_dir(shift_id) / STATE_FILE

    def load_plan(self, shift_id: str) -> ShiftPlan:
        path = self._shift_file(shift_id)
        if not path.is_file():
            raise ShiftNotFound(f"班次 {shift_id!r} 尚未写盘或不存在")
        try:
            return ShiftPlan.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            raise ShiftNotFound(f"班次 {shift_id!r} 的 shift.json 无法读取: {exc}") from exc

    def load_state(self, plan: ShiftPlan) -> ShiftState | None:
        path = self._state_file(plan.shift_id)
        if not path.is_file():
            return None
        try:
            return ShiftState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, KeyError, json.JSONDecodeError):
            return None

    def _save_state(self, plan: ShiftPlan, state: ShiftState) -> None:
        state.updated_at = now_iso()
        atomic_write_json(self._state_file(plan.shift_id), state.to_dict())

    # -- content index / dedup --------------------------------------------- #
    def _load_content_index(self) -> dict[str, Any]:
        path = self.root / CONTENT_INDEX
        if not path.is_file():
            return {"version": SCHEMA_VERSION, "contents": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"version": SCHEMA_VERSION, "contents": {}}
        data.setdefault("contents", {})
        return data

    def _save_content_index(self, index: dict[str, Any]) -> None:
        atomic_write_json(self.root / CONTENT_INDEX, index)

    def _remember_content(
        self, index: dict[str, Any], sha: str, rel_path: str, size: int
    ) -> None:
        index.setdefault("contents", {})[sha] = {"path": rel_path, "size": size}
        self._save_content_index(index)

    def find_verified_content(
        self, sha: str, size: int, inventory: Inventory | None = None
    ) -> Optional[str]:
        """Return the root-relative path of an existing, hash-verified blob."""
        index = self._load_content_index()
        rec = index.get("contents", {}).get(sha)
        if rec:
            rel = rec.get("path")
            cand = self.root / str(rel)
            if (
                rel
                and cand.is_file()
                and cand.stat().st_size == size
                and sha256_file(cand) == sha
            ):
                return str(rel)
        # Index missing/stale: hash candidates on disk until we find the one.
        inv = inventory or scan_inventory(self.root)
        for rel, file_size in inv.deb_files:
            if file_size != size:
                continue
            cand = self.root / rel
            if sha256_file(cand) == sha:
                self._remember_content(index, sha, rel, file_size)
                return rel
        return None

    def _choose_dest_rel(self, source_basename: str, sha: str) -> Path:
        """Pick a pool path; same name + different digest gets a suffix."""
        canonical = POOL_MAIN_DIR / source_basename
        canonical_path = self.root / canonical
        if not canonical_path.exists():
            return canonical
        stem, suffix = os.path.splitext(source_basename)
        short = POOL_MAIN_DIR / f"{stem}__{sha[:12]}{suffix}"
        if not (self.root / short).exists():
            return short
        # Extremely unlikely prefix collision; disambiguate with full digest.
        full = POOL_MAIN_DIR / f"{stem}__sha{sha}{suffix}"
        return full

    # -- public API: write / resume / view ---------------------------------- #
    def write_shift(self, plan: ShiftPlan, repo: Repository) -> dict[str, Any]:
        validate_shift_id(plan.shift_id)
        with self._write_lock():
            shift_path = self._shift_file(plan.shift_id)
            if shift_path.is_file():
                frozen = self.load_plan(plan.shift_id)
                if frozen.fingerprint() != plan.fingerprint():
                    raise ShiftPlanMismatch(
                        f"班次 {plan.shift_id} 已开始写盘，只接受原方案；"
                        "请用原表单数据重试，或为新方案使用新的班次编号"
                    )
                # Same plan: resume the frozen (original) record.
                state = self.load_state(frozen) or ShiftState.new(frozen)
                return self._run(frozen, state, repo)

            self.ensure_layout()
            self.shift_dir(plan.shift_id).mkdir(parents=True, exist_ok=True)
            atomic_write_json(shift_path, plan.to_dict())
            state = ShiftState.new(plan)
            self._save_state(plan, state)
            return self._run(plan, state, repo)

    def resume_shift(self, shift_id: str, repo: Repository) -> dict[str, Any]:
        with self._write_lock():
            plan = self.load_plan(shift_id)
            state = self.load_state(plan) or ShiftState.new(plan)
            return self._run(plan, state, repo)

    def get_view(self, shift_id: str) -> dict[str, Any]:
        plan = self.load_plan(shift_id)
        state = self.load_state(plan)
        if state is None:
            state = ShiftState.new(plan)
            state.status = "writing"
        return self.view(plan, state)

    def list_views(self) -> list[dict[str, Any]]:
        shifts_root = self.root / "shifts"
        if not shifts_root.is_dir():
            return []
        views: list[dict[str, Any]] = []
        for child in sorted(shifts_root.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or not (child / SHIFT_FILE).is_file():
                continue
            try:
                plan = ShiftPlan.from_dict(
                    json.loads((child / SHIFT_FILE).read_text(encoding="utf-8"))
                )
            except (ValueError, KeyError, json.JSONDecodeError, OSError):
                continue
            state = self.load_state(plan)
            if state is None:
                state = ShiftState.new(plan)
                state.status = "writing"
            views.append(self.view(plan, state))
        return views

    def status_view(self) -> dict[str, Any]:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError:
            # e.g. default /usb does not exist and the process lacks permission;
            # report the situation to the UI instead of failing the request.
            pass
        inv = scan_inventory(self.root)
        disk = None
        try:
            usage = shutil.disk_usage(self.root)
            disk = {
                "total_bytes": usage.total,
                "free_bytes": usage.free,
                "used_bytes": usage.used,
            }
        except OSError:
            disk = None
        writable = self.root.is_dir() and os.access(self.root, os.W_OK)
        views = self.list_views()
        return {
            "root": str(self.root),
            "exists": self.root.is_dir(),
            "writable": writable,
            "disk": disk,
            "inventory": inv.to_dict(),
            "shift_count": len(views),
            "ready_shift_count": sum(1 for v in views if v["ready"]),
            "shifts": views,
        }

    def verify_shift(self, shift_id: str) -> dict[str, Any]:
        """Re-hash every package recorded for a shift against the stick."""
        plan = self.load_plan(shift_id)
        state = self.load_state(plan) or ShiftState.new(plan)
        results: list[dict[str, Any]] = []
        all_ok = True
        for ps in state.packages:
            ok = False
            reason = None
            path = self.root / ps.store_path if ps.store_path else None
            if ps.store_path is None or path is None or not path.is_file():
                reason = "package file missing on stick"
            elif path.stat().st_size != ps.size:
                reason = f"size mismatch: disk={path.stat().st_size} expected={ps.size}"
            elif sha256_file(path) != ps.sha256:
                reason = "SHA-256 mismatch"
            else:
                ok = True
            all_ok = all_ok and ok
            results.append(
                {
                    "name": ps.name,
                    "version": ps.version,
                    "sha256": ps.sha256,
                    "store_path": ps.store_path,
                    "ok": ok,
                    "reason": reason,
                }
            )
        return {"shift_id": shift_id, "all_ok": all_ok, "packages": results}

    def manifest_file(self, shift_id: str, filename: str) -> Path:
        plan = self.load_plan(shift_id)
        if not MANIFEST_NAME_RE.match(filename):
            raise BadManifestName(f"不允许访问的清单文件名: {filename!r}")
        state = self.load_state(plan)
        marker = self.shift_dir(shift_id) / READY_NAME
        if state is None or state.status != "ready" or not marker.is_file():
            raise ManifestNotReady(
                f"班次 {shift_id} 的两份主机清单尚未全部核验完成，暂不可用"
            )
        mdir = (self.shift_dir(shift_id) / MANIFEST_DIR).resolve()
        path = (mdir / filename).resolve()
        if mdir not in path.parents or not path.is_file():
            raise ManifestNotFound(f"清单文件不存在: {filename}")
        return path

    # -- view serialization ------------------------------------------------- #
    def view(self, plan: ShiftPlan, state: ShiftState) -> dict[str, Any]:
        mdir = self.shift_dir(plan.shift_id) / MANIFEST_DIR
        manifest_files = (
            sorted(p.name for p in mdir.iterdir() if p.is_file())
            if mdir.is_dir()
            else []
        )
        hosts_view = []
        for h in plan.hosts:
            label = safe_host_label(h.name)
            hosts_view.append(
                {
                    "index": h.index,
                    "name": h.name,
                    "label": label,
                    "manifest": f"host-{h.index}-{label}.manifest",
                    "order_file": f"host-{h.index}-{label}.install-order.txt",
                    "package_count": len(h.order_keys),
                }
            )
        return {
            "shift_id": plan.shift_id,
            "status": state.status,
            "ready": state.status == "ready",
            "resumable": state.status != "ready",
            "created_at": plan.created_at,
            "started_at": state.started_at,
            "updated_at": state.updated_at,
            "ready_at": state.ready_at,
            "budget": plan.budget,
            "fingerprint": plan.fingerprint(),
            "hosts": hosts_view,
            "packages": [p.to_dict() for p in state.packages],
            "accounting": state.accounting,
            "error": state.error,
            "manifest_files": manifest_files,
        }

    # -- the resumable write machine ---------------------------------------- #
    def _fail(
        self,
        plan: ShiftPlan,
        state: ShiftState,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state.status = "failed"
        state.error = {"code": code, "message": message, "details": details or {}}
        self._save_state(plan, state)
        return self.view(plan, state)

    def _cleanup_own_temp_parts(self, shift_id: str) -> None:
        pmain = self.root / POOL_MAIN_DIR
        if not pmain.is_dir():
            return
        prefix = f"{TEMP_PREFIX}{shift_id}-"
        for path in pmain.iterdir():
            try:
                if path.is_file() and path.name.startswith(prefix) and path.name.endswith(
                    TEMP_SUFFIX
                ):
                    path.unlink()
            except OSError:
                pass

    def _copy_verified(
        self, repo: Repository, pkg: ShiftPackage, dest_rel: str, shift_id: str
    ) -> None:
        src = (repo.root / pkg.source_filename).resolve()
        if not src.is_file():
            raise PackageVerifyError(
                f"source package missing: {pkg.source_filename}"
            )
        dest = self.root / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.parent / (
            f"{TEMP_PREFIX}{shift_id}-{pkg.sha256[:12]}-{os.getpid()}-"
            f"{uuid.uuid4().hex[:8]}{TEMP_SUFFIX}"
        )
        hasher = hashlib.sha256()
        written = 0
        try:
            with src.open("rb") as fin, tmp.open("wb") as fout:
                while True:
                    block = fin.read(1024 * 1024)
                    if not block:
                        break
                    hasher.update(block)
                    fout.write(block)
                    written += len(block)
                fout.flush()
                os.fsync(fout.fileno())
            actual = hasher.hexdigest()
            if actual != pkg.sha256:
                raise PackageVerifyError(
                    f"{pkg.name} {pkg.version} SHA-256 核验失败: "
                    f"expected {pkg.sha256[:16]}… got {actual[:16]}…"
                )
            if written != pkg.size:
                raise PackageVerifyError(
                    f"{pkg.name} {pkg.version} size mismatch: "
                    f"expected {pkg.size} bytes, copied {written}"
                )
            os.replace(tmp, dest)
            fsync_directory(dest.parent)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _run(
        self, plan: ShiftPlan, state: ShiftState, repo: Repository
    ) -> dict[str, Any]:
        sid = plan.shift_id
        state.status = "writing"
        state.error = None
        self._save_state(plan, state)

        # Stale partial files from a previous killed attempt of THIS shift.
        self._cleanup_own_temp_parts(sid)

        inventory = scan_inventory(self.root)
        pkg_states = state.pkg_map()

        # Resolve every union package into an action:
        #   ("reuse", path)  -> an existing blob hash-verifies, copy nothing
        #   ("copy", path)   -> write (new file or in-place repair of a
        #                       missing/tampered previously recorded path)
        # New bytes are counted once per digest even if two plan keys share
        # identical content.
        resolutions: list[tuple[ShiftPackage, PkgState, str, str]] = []
        needed_by_sha: dict[str, int] = {}
        reused = 0
        for pkg in plan.packages:
            ps = pkg_states[pkg_key(pkg.name, pkg.version)]
            if ps.status == "verified" and ps.store_path:
                existing = self.root / ps.store_path
                if (
                    existing.is_file()
                    and existing.stat().st_size == pkg.size
                    and sha256_file(existing) == pkg.sha256
                ):
                    resolutions.append((pkg, ps, "reuse", ps.store_path))
                    reused += 1
                    continue
                # Recorded as verified but the file is gone/tampered.  If the
                # recorded destination still exists, repair it in place
                # (temp + atomic replace) instead of minting a collision name.
                ps.status = "pending"
                ps.last_error = "盘上文件缺失或摘要不符，重新补写"
                if ps.store_path and (self.root / ps.store_path).exists():
                    resolutions.append((pkg, ps, "copy", ps.store_path))
                    needed_by_sha.setdefault(pkg.sha256, pkg.size)
                    continue
                ps.store_path = None

            rel = self.find_verified_content(pkg.sha256, pkg.size, inventory)
            if rel is not None:
                ps.store_path = rel
                ps.status = "verified"
                ps.last_error = None
                resolutions.append((pkg, ps, "reuse", rel))
                reused += 1
                continue

            dest_rel = self._choose_dest_rel(
                os.path.basename(pkg.source_filename), pkg.sha256
            ).as_posix()
            resolutions.append((pkg, ps, "copy", dest_rel))
            needed_by_sha.setdefault(pkg.sha256, pkg.size)

        needed_bytes = sum(needed_by_sha.values())
        projected = inventory.existing_bytes + inventory.inflight_bytes + needed_bytes
        try:
            free_bytes = shutil.disk_usage(self.root).free
        except OSError:
            free_bytes = None

        state.accounting = {
            "budget": plan.budget,
            "existing_deb_bytes": inventory.existing_bytes,
            "existing_deb_count": inventory.deb_count,
            "inflight_part_bytes": inventory.inflight_bytes,
            "inflight_part_count": inventory.part_count,
            "needed_bytes": needed_bytes,
            "needed_content_count": len(needed_by_sha),
            "reused_package_count": reused,
            "projected_bytes": projected,
            "remaining_quota": plan.budget - inventory.existing_bytes - inventory.inflight_bytes,
            "disk_free_bytes": free_bytes,
        }
        self._save_state(plan, state)

        # The cumulative cap is a write-admission gate for bytes this shift
        # still has to place on the stick.  When every package is already
        # hash-verified (needed == 0) the retry writes nothing; later shifts
        # growing the shared stick must not revoke an old shift's READY state.
        if needed_bytes > 0 and projected > plan.budget:
            return self._fail(
                plan,
                state,
                "capacity_exceeded",
                "盘上已有与正在写入的 .deb 计入后，本次缺口超出网页填写的字节上限；"
                "清理盘上无关 .deb 或提高上限后可用同一班次重试",
                dict(state.accounting),
            )
        if needed_bytes > 0 and free_bytes is not None and needed_bytes > free_bytes:
            return self._fail(
                plan,
                state,
                "disk_full",
                "U 盘文件系统剩余空间不足以写入缺失的包",
                dict(state.accounting),
            )

        index = self._load_content_index()
        for pkg, ps, kind, target in resolutions:
            if kind == "reuse":
                # Already verified (state or content store): nothing to copy.
                ps.status = "verified"
                ps.store_path = target
                ps.last_error = None
                continue

            dest_rel = target
            ps.attempts += 1
            ps.status = "pending"
            ps.last_error = None
            self._save_state(plan, state)
            try:
                self._copy_verified(repo, pkg, dest_rel, sid)
            except PackageVerifyError as exc:
                ps.status = "failed"
                ps.last_error = str(exc)
                self._save_state(plan, state)
                return self._fail(
                    plan, state, "verify_failed",
                    f"包 {pkg.name} {pkg.version} 写入后 SHA-256 核验失败：{exc}",
                    {"package": [pkg.name, pkg.version], "sha256": pkg.sha256},
                )
            except OSError as exc:
                ps.status = "failed"
                ps.last_error = str(exc)
                self._save_state(plan, state)
                code = "disk_full" if exc.errno == errno.ENOSPC else "copy_failed"
                message = (
                    "写入时 U 盘空间耗尽（ENOSPC），班次已中断；"
                    "释放空间后重试只补未完成的包"
                    if code == "disk_full"
                    else f"写入包 {pkg.name} 时发生 I/O 错误: {exc}"
                )
                return self._fail(
                    plan,
                    state,
                    code,
                    message,
                    {"package": [pkg.name, pkg.version], "errno": exc.errno},
                )

            ps.store_path = dest_rel
            ps.status = "verified"
            ps.last_error = None
            self._remember_content(index, pkg.sha256, dest_rel, pkg.size)
            self._save_state(plan, state)

        # Every package required by both hosts is verified -> publish the two
        # host manifest sets together (directory swap + READY commit marker).
        try:
            self._publish_manifests(plan, state)
        except OSError as exc:
            return self._fail(
                plan, state, "manifest_publish_failed",
                f"清单发布失败: {exc}", {"errno": getattr(exc, "errno", None)},
            )

        state.status = "ready"
        state.manifests_published = True
        state.ready_at = now_iso()
        state.error = None
        self._save_state(plan, state)
        return self.view(plan, state)

    # -- manifest rendering / atomic publication ---------------------------- #
    def _render_manifest(
        self, plan: ShiftPlan, host: ShiftHost, pkg_states: dict[str, PkgState]
    ) -> str:
        label = safe_host_label(host.name)
        order_name = f"host-{host.index}-{label}.install-order.txt"
        lines = [
            f"# 班次 {plan.shift_id} · 主机 {host.name} 的离线装包清单",
            f"# 生成时间(UTC): {plan.created_at}",
            "# 适用: 两台不能联网的 Debian 主机之一；本清单与另一台主机的清单同属一个班次。",
            "# 用法（把 U 盘挂载后，进入本文件所在目录）:",
            f"#   cd <U盘挂载点>/shifts/{plan.shift_id}/manifests",
            f"#   sudo dpkg -i $(cat {order_name})",
            "# 校验全部包: sha256sum -c SHA256SUMS",
            "# 列: name<TAB>version<TAB>architecture<TAB>size_bytes<TAB>sha256<TAB>stick_path(相对U盘根)",
        ]
        for name, version in host.order_keys:
            pkg = plan.pkg(name, version)
            ps = pkg_states[pkg_key(pkg.name, pkg.version)]
            lines.append(
                "\t".join(
                    [
                        pkg.name,
                        pkg.version,
                        pkg.architecture,
                        str(pkg.size),
                        pkg.sha256,
                        ps.store_path or "",
                    ]
                )
            )
        lines.append("")
        lines.append(f"# total packages: {len(host.order_keys)}")
        lines.append(f"# shift budget (web byte limit): {plan.budget} bytes")
        return "\n".join(lines) + "\n"

    def _publish_manifests(self, plan: ShiftPlan, state: ShiftState) -> None:
        sid = plan.shift_id
        sdir = self.shift_dir(sid)
        mdir = sdir / MANIFEST_DIR
        staging = sdir / f".manifests-staging-{uuid.uuid4().hex[:8]}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        pkg_states = state.pkg_map()
        files: dict[str, str] = {}
        sums: list[str] = []
        listed_paths: set[str] = set()

        for host in plan.hosts:
            label = safe_host_label(host.name)
            manifest_name = f"host-{host.index}-{label}.manifest"
            order_name = f"host-{host.index}-{label}.install-order.txt"
            files[manifest_name] = self._render_manifest(plan, host, pkg_states)
            order_lines: list[str] = []
            for name, version in host.order_keys:
                pkg = plan.pkg(name, version)
                ps = pkg_states[pkg_key(pkg.name, pkg.version)]
                assert ps.store_path
                # Path from the manifests directory back to the stick root.
                rel_from_manifest = os.path.relpath(
                    self.root / ps.store_path, mdir
                )
                order_lines.append(rel_from_manifest)
                if ps.store_path not in listed_paths:
                    listed_paths.add(ps.store_path)
                    sums.append(f"{pkg.sha256}  {rel_from_manifest}")
            files[order_name] = "\n".join(order_lines) + "\n"

        files["SHA256SUMS"] = "\n".join(sums) + "\n"
        files["README.txt"] = (
            f"班次 {sid} 的离线装包档案（由 offline-deb-web 写盘）\n"
            f"生成时间(UTC): {plan.created_at}\n\n"
            "目录内容:\n"
            "  host-1-*.manifest / host-1-*.install-order.txt  第一台主机的清单与安装顺序\n"
            "  host-2-*.manifest / host-2-*.install-order.txt  第二台主机的清单与安装顺序\n"
            "  SHA256SUMS                                      本班次全部 .deb 的 SHA-256\n"
            "  ../../pool/main/...                             去重后的 .deb 包池（多班次共用）\n\n"
            "在目标主机上:\n"
            "  1. 把本 U 盘插到主机并挂载（ext4 可直接挂载）。\n"
            "  2. cd 到本目录 shifts/<班次>/manifests。\n"
            "  3. sha256sum -c SHA256SUMS 核对包。\n"
            "  4. sudo dpkg -i $(cat host-<n>-<主机名>.install-order.txt)\n"
            "  5. 如有遗留配置问题: sudo apt-get -f install\n"
            "\n"
            "同一内容的包在整只 U 盘上只存一份；同名但摘要不同的包以\n"
            "<原名>__<摘要前12位>.deb 并存，清单中的路径已分别指向它们。\n"
        )

        for filename, text in files.items():
            (staging / filename).write_text(text, encoding="utf-8")

        # Atomic-ish swap of the whole manifest set.
        if mdir.exists():
            shutil.rmtree(mdir)
        os.rename(staging, mdir)
        fsync_directory(sdir)

        marker = {
            "shift_id": sid,
            "ready_at": now_iso(),
            "manifest_files": sorted(files),
        }
        atomic_write_json(sdir / READY_NAME, marker)
        fsync_directory(sdir)


# --------------------------------------------------------------------------- #
# Process-wide accessor (mirrors app.main.get_repo)
# --------------------------------------------------------------------------- #
_store: Optional[UsbStick] = None
_store_lock = threading.Lock()


def get_usb_store() -> UsbStick:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                root = os.environ.get(USB_ROOT_ENV, DEFAULT_USB_ROOT)
                _store = UsbStick(Path(root))
    return _store


def reset_usb_store(root: str | Path | None = None) -> UsbStick:
    """Drop the cached store (tests / reconfiguration)."""
    global _store
    with _store_lock:
        if root is not None:
            os.environ[USB_ROOT_ENV] = str(root)
        _store = UsbStick(Path(os.environ.get(USB_ROOT_ENV, DEFAULT_USB_ROOT)))
        return _store
