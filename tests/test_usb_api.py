"""HTTP tests for the USB write endpoints (FastAPI TestClient, no network)."""

from __future__ import annotations

import urllib.parse
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent / "repo"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DEB_REPO_ROOT", str(REPO))
    usb_root = tmp_path / "usb-root"
    monkeypatch.setenv("DEB_USB_ROOT", str(usb_root))
    # Import inside the fixture (like tests/test_api.py) so the module reads
    # the configured environment; patch the bound constants for robustness.
    from app import main, usbwrite

    monkeypatch.setattr(main, "REPO_ROOT", str(REPO))
    monkeypatch.setattr(main, "_repo", None)
    monkeypatch.setattr(usbwrite, "_store", None)
    with TestClient(main.app) as c:
        yield c


def _body(shift_id="day-01", usb_bytes=3_000_000, *,
          wanted_a=("webapp",), wanted_b=("sys-utils", "webapp")):
    return {
        "shift_id": shift_id,
        "usb_bytes": usb_bytes,
        "host_a": {
            "name": "host-a", "architecture": "amd64",
            "foreign_architectures": [],
            "installed": [
                {"name": "libc6", "version": "2.36-9+deb12u3"},
                {"name": "coreutils", "version": "9.1-1"},
            ],
            "wanted": list(wanted_a),
        },
        "host_b": {
            "name": "host-b", "architecture": "amd64",
            "foreign_architectures": [],
            "installed": [{"name": "libc6", "version": "2.36-9+deb12u3"}],
            "wanted": list(wanted_b),
        },
    }


def test_index_page_has_usb_write_entry(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "/api/usb/write" in r.text
    assert "shift-id" in r.text
    assert "写盘" in r.text


def test_usb_status_empty_stick(client):
    r = client.get("/api/usb/status")
    assert r.status_code == 200
    data = r.json()
    assert data["root"].endswith("usb-root")
    assert data["inventory"]["deb_count"] == 0
    assert data["shifts"] == []
    assert data["disk"] is not None and data["disk"]["free_bytes"] > 0


def test_write_happy_path_status_shifts_and_manifest_fetch(client):
    r = client.post("/api/usb/write", json=_body())
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["status"] == "ready"
    assert view["ready"] is True
    assert view["shift_id"] == "day-01"
    assert len(view["packages"]) == 6
    assert all(p["status"] == "verified" for p in view["packages"])
    assert {h["name"] for h in view["hosts"]} == {"host-a", "host-b"}

    r = client.get("/api/usb/status")
    status = r.json()
    assert status["shift_count"] == 1
    assert status["ready_shift_count"] == 1
    assert status["inventory"]["deb_count"] == 6
    assert status["inventory"]["deb_bytes"] == 1_010_000

    r = client.get("/api/usb/shifts/day-01")
    assert r.status_code == 200 and r.json()["ready"] is True

    r = client.get("/api/usb/shifts/day-01/manifests")
    assert r.status_code == 200
    files = r.json()["files"]
    names = {f["name"] for f in files}
    assert "host-1-host-a.manifest" in names
    assert "host-2-host-b.install-order.txt" in names
    assert "SHA256SUMS" in names

    r = client.get("/api/usb/shifts/day-01/manifests/host-1-host-a.manifest")
    assert r.status_code == 200
    assert "班次 day-01" in r.text
    assert "webapp" in r.text
    assert "pool/main/webapp_1.4.2-1_amd64.deb" in r.text

    r = client.get(
        "/api/usb/shifts/day-01/manifests/host-2-host-b.install-order.txt"
    )
    assert r.status_code == 200
    lines = [ln for ln in r.text.splitlines() if ln.strip()]
    assert lines and all(ln.startswith("../../../pool/main/") for ln in lines)

    r = client.post("/api/usb/shifts/day-01/verify")
    assert r.status_code == 200
    assert r.json()["all_ok"] is True


def test_chinese_shift_id_round_trips(client):
    sid = "白班-20261201"
    r = client.post("/api/usb/write", json=_body(shift_id=sid))
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is True

    quoted = urllib.parse.quote(sid)
    r = client.get(f"/api/usb/shifts/{quoted}")
    assert r.status_code == 200
    assert r.json()["shift_id"] == sid

    r = client.get(f"/api/usb/shifts/{quoted}/manifests")
    assert r.status_code == 200
    assert r.json()["ready"] is True


def test_bad_shift_id_is_422(client):
    r = client.post("/api/usb/write", json=_body(shift_id="../escape"))
    assert r.status_code == 422
    r = client.post("/api/usb/write", json=_body(shift_id=""))
    assert r.status_code == 422


def test_write_with_infeasible_plan_is_409(client):
    r = client.post("/api/usb/write", json=_body(usb_bytes=1000))
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert isinstance(detail, dict)
    assert detail["plan"]["ok"] is False
    assert "space_failure" in detail["plan"]


def test_same_shift_different_plan_conflicts_same_plan_resumes(client):
    assert client.post("/api/usb/write", json=_body("fixed")).status_code == 200

    other = _body("fixed", wanted_a=("monitoring",), wanted_b=("agent-compat",),
                  usb_bytes=10_000_000)
    # The helper still uses host-a's installed libc6+coreutils; monitoring and
    # agent-compat need metric-agent provided by monitoring itself.
    r = client.post("/api/usb/write", json=other)
    assert r.status_code == 409
    assert "原方案" in r.json()["detail"]

    # Identical payload -> idempotent resume.
    r = client.post("/api/usb/write", json=_body("fixed"))
    assert r.status_code == 200
    assert r.json()["ready"] is True


def test_capacity_failure_is_recorded_manifests_gated_and_retry_recovers(
    client, tmp_path
):
    usb = tmp_path / "usb-root"
    pool_main = usb / "pool" / "main"
    pool_main.mkdir(parents=True)
    # 5 MB of pre-existing .deb counts against the 3 MB web limit.
    (pool_main / "preexisting-large.deb").write_bytes(b"q" * 5_000_000)

    r = client.post("/api/usb/write", json=_body("cap-01", usb_bytes=3_000_000))
    assert r.status_code == 200  # stick-side failure is a shift state, not 5xx
    view = r.json()
    assert view["status"] == "failed"
    assert view["error"]["code"] == "capacity_exceeded"
    assert view["accounting"]["existing_deb_bytes"] == 5_000_000

    r = client.get("/api/usb/shifts/cap-01/manifests")
    assert r.status_code == 200 and r.json()["ready"] is False
    assert r.json()["files"] == []

    r = client.get("/api/usb/shifts/cap-01/manifests/SHA256SUMS")
    assert r.status_code == 409  # manifests not published yet

    # Free the cap by removing the unrelated pre-existing deb, then retry.
    (pool_main / "preexisting-large.deb").unlink()
    r = client.post("/api/usb/shifts/cap-01/retry")
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is True

    r = client.get("/api/usb/shifts/cap-01/manifests/SHA256SUMS")
    assert r.status_code == 200
    assert "webapp" in r.text  # checksums reference the pool files


def test_retry_unknown_shift_is_404(client):
    r = client.post("/api/usb/shifts/nope/retry")
    assert r.status_code == 404


def test_shift_detail_unknown_is_404(client):
    r = client.get("/api/usb/shifts/nope")
    assert r.status_code == 404
