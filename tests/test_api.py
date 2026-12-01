"""End-to-end HTTP tests against the FastAPI app (TestClient, no network)."""

import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent / "repo"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("DEB_REPO_ROOT", str(REPO))
    from app import main

    monkeypatch.setattr(main, "_repo", None)  # force reload against demo repo
    with TestClient(main.app) as c:
        yield c


def _body(usb_bytes=10_000_000, wanted_a=("webapp",),
          wanted_b=("sys-utils", "webapp"), installed=None):
    def host(name, wanted):
        return {
            "name": name, "architecture": "amd64",
            "foreign_architectures": [],
            "installed": installed or [
                {"name": "libc6", "version": "2.36-9+deb12u3"}],
            "wanted": list(wanted),
        }
    return {
        "usb_bytes": usb_bytes,
        "host_a": host("host-a", wanted_a),
        "host_b": host("host-b", wanted_b),
    }


def test_health_and_repository_exclusion_visible(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["package_count"] == 11
    assert r.json()["excluded_count"] == 1

    r = client.get("/api/repository")
    data = r.json()
    assert len(data["packages"]) == 11
    assert data["excluded"][0]["name"] == "broken-pkg"
    assert "SHA-256" in data["excluded"][0]["reason"]


def test_index_page_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "离线" in r.text
    assert "api/plan" in r.text


def test_plan_success_payload(client):
    r = client.post("/api/plan", json=_body())
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    plan = data["plan"]
    assert plan["union_bytes"] <= 10_000_000
    host_names = {p["name"] for p in plan["hosts"][0]["install_order"]}
    assert "webapp" in host_names
    # install order: deps before dependents
    order = [p["name"] for p in plan["hosts"][0]["install_order"]]
    assert order.index("libcurl4") < order.index("webapp")


def test_plan_space_failure_blocks_download(client):
    r = client.post("/api/plan", json=_body(usb_bytes=1000))
    data = r.json()
    assert data["ok"] is False
    assert data["space_failure"]["smallest_union_bytes"] > 1000
    assert "dependency_failures" not in data

    r = client.post("/api/download", json=_body(usb_bytes=1000))
    assert r.status_code == 409  # no download without a feasible plan


def test_plan_dependency_failure_reported(client):
    body = _body()
    body["host_a"]["installed"] = []  # libc6 missing and not in index
    r = client.post("/api/plan", json=body)
    data = r.json()
    assert data["ok"] is False
    assert data["dependency_failures"][0]["host"] == "host-a"
    assert "libc6" in data["dependency_failures"][0]["relation"]

    r = client.post("/api/download", json=body)
    assert r.status_code == 409


def test_unknown_package_is_400(client):
    body = _body()
    body["host_a"]["wanted"] = ["not-in-index"]
    r = client.post("/api/plan", json=body)
    assert r.status_code == 400
    assert "not-in-index" in r.json()["detail"]


def test_bad_version_string_is_422(client):
    body = _body()
    body["host_a"]["installed"][0]["version"] = "1.0-"  # empty revision
    r = client.post("/api/plan", json=body)
    assert r.status_code == 422


def test_download_zip_contents(client):
    r = client.post("/api/download", json=_body())
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert "attachment" in r.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = zf.namelist()
    assert "SHA256SUMS" in names
    assert any(n.startswith("pool/") and n.endswith(".deb") for n in names)
    assert any("host-1" in n and n.endswith(".manifest") for n in names)
    assert int(r.headers["x-bundle-deb-count"]) == len(
        [n for n in names if n.startswith("pool/")])


def test_shared_dedup_reflected_in_bundle(client):
    r = client.post("/api/plan", json=_body(wanted_a=("webapp",),
                                             wanted_b=("webapp",)))
    plan = r.json()["plan"]
    assert plan["union_bytes"] == plan["hosts"][0]["host_bytes"]
    assert any("共用" in s or "webapp" in s for s in plan["shared_packages"])
