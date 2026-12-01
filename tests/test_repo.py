"""Tests for repository loading: index parsing, SHA-256 exclusion, dedup data."""

import hashlib
from pathlib import Path

import pytest

from app.repo import load_repository


def _write_index(root: Path, paragraphs: list[str]) -> None:
    (root / "Packages").write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")


def _deb(root: Path, filename: str, content: bytes) -> Path:
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _paragraph(name, version, filename, sha, size, depends="", arch="amd64"):
    lines = [
        f"Package: {name}", f"Version: {version}", f"Architecture: {arch}",
        f"Filename: {filename}", f"Size: {size}", f"SHA256: {sha}",
    ]
    if depends:
        lines.append(f"Depends: {depends}")
    return "\n".join(lines)


def test_loads_valid_packages_and_parses_fields(tmp_path):
    data = b"payload-one"
    sha = hashlib.sha256(data).hexdigest()
    _deb(tmp_path, "pool/main/a_1.0_amd64.deb", data)
    _write_index(tmp_path, [
        _paragraph("a", "1.0", "pool/main/a_1.0_amd64.deb", sha, len(data),
                   depends="libc6 (>= 2.34) | libc6 (>= 2.31)"),
    ])
    repo = load_repository(tmp_path)
    assert len(repo.packages) == 1
    entry = repo.find("a", "1.0")
    assert entry is not None
    assert entry.depends[0].alternatives[0].version == "2.34"
    assert repo.candidate_versions("a") == [entry]


def test_checksum_mismatch_excludes_entry(tmp_path):
    good = b"good"
    bad = b"tampered"
    good_sha = hashlib.sha256(good).hexdigest()
    bad_sha = hashlib.sha256(b"original").hexdigest()
    _deb(tmp_path, "pool/main/good_1.0_amd64.deb", good)
    _deb(tmp_path, "pool/main/bad_1.0_amd64.deb", bad)
    _write_index(tmp_path, [
        _paragraph("good", "1.0", "pool/main/good_1.0_amd64.deb",
                   good_sha, len(good)),
        _paragraph("bad", "1.0", "pool/main/bad_1.0_amd64.deb",
                   bad_sha, len(bad)),
    ])
    repo = load_repository(tmp_path)
    assert repo.find("good", "1.0") is not None
    assert repo.find("bad", "1.0") is None
    assert len(repo.excluded) == 1
    assert "SHA-256 mismatch" in repo.excluded[0].reason
    assert repo.excluded[0].name == "bad"
    # The corrupted entry must not be available as a provider either.
    assert repo.candidate_versions("bad") == []


def test_missing_file_excludes_entry(tmp_path):
    sha = hashlib.sha256(b"x").hexdigest()
    _write_index(tmp_path, [
        _paragraph("ghost", "1.0", "pool/main/ghost_1.0_amd64.deb", sha, 1),
    ])
    repo = load_repository(tmp_path)
    assert repo.packages == {}
    assert repo.excluded[0].reason == ".deb file missing"


def test_folded_and_blank_lines(tmp_path):
    data = b"x"
    sha = hashlib.sha256(data).hexdigest()
    _deb(tmp_path, "pool/main/x_1_amd64.deb", data)
    (tmp_path / "Packages").write_text(
        "Package: x\nVersion: 1\nArchitecture: amd64\n"
        "Filename: pool/main/x_1_amd64.deb\nSize: 1\nSHA256: " + sha + "\n"
        "Description: line one\n line two\n\n", encoding="utf-8")
    repo = load_repository(tmp_path)
    assert repo.find("x", "1").raw["Description"] == "line one\nline two"


def test_path_escape_is_excluded(tmp_path):
    data = b"x"
    sha = hashlib.sha256(data).hexdigest()
    _deb(tmp_path, "pool/main/x_1_amd64.deb", data)
    _write_index(tmp_path, [
        _paragraph("x", "1", "../../etc/evil.deb", sha, 1),
    ])
    repo = load_repository(tmp_path)
    assert repo.packages == {}
    assert "escapes" in repo.excluded[0].reason


def test_duplicate_entry_rejected(tmp_path):
    data = b"x"
    sha = hashlib.sha256(data).hexdigest()
    _deb(tmp_path, "pool/main/x_1_amd64.deb", data)
    _write_index(tmp_path, [
        _paragraph("x", "1", "pool/main/x_1_amd64.deb", sha, 1),
        _paragraph("x", "1", "pool/main/x_1_amd64.deb", sha, 1),
    ])
    with pytest.raises(ValueError):
        load_repository(tmp_path)


def test_demo_repo_has_one_excluded_corrupt_package():
    # The shipped demo repository (12 .deb, one corrupted on purpose).
    repo = load_repository(Path(__file__).resolve().parent.parent / "repo")
    assert len(repo.packages) == 11
    assert {e.name for e in repo.excluded} == {"broken-pkg"}
