"""Unit tests for Debian version comparison (pinned dpkg vectors + relations)."""

import pytest

from app.version import compare_versions, parse_version, satisfies_relation


@pytest.mark.parametrize(
    "smaller,larger",
    [
        # Debian policy handbook examples.
        ("1.0~rc1", "1.0"),
        ("1.0~~", "1.0~"),
        ("1.0~", "1.0"),
        ("1.0", "1.0-1"),
        ("1.0-1", "1.1"),
        ("1.1", "1.1.1"),
        # Epoch dominates everything.
        ("9:1.0", "10:0.1"),
        ("1:9.9-9", "2:0.9-1"),
        # Letters sort after end-of-string, before non-alpha symbols.
        ("1.0a", "1.0b"),
        ("1.0", "1.0a"),
        ("1.0a", "1.0.a"),
        # Numeric runs compare as integers (leading zeros ignored).
        ("1.009", "1.10"),
        ("1.0.1", "1.0.10"),
        # Revision part participates too.
        ("1.0-1", "1.0-2"),
        ("1.0-1~bpo12+1", "1.0-1"),
        # Tilde vs revision.
        ("0~", "0"),
        ("0~~1", "0~1"),
        # Real-world Debian strings.
        ("7.88.1-10+deb12u5", "7.88.1-10+deb12u6"),
        ("3.0.11-1~deb12u2", "3.0.11-1"),
        ("2.9.14+dfsg-1.3~deb12u1", "2.9.14+dfsg-1.3"),
    ],
)
def test_ordering(smaller, larger):
    assert compare_versions(smaller, larger) == -1
    assert compare_versions(larger, smaller) == 1
    assert compare_versions(smaller, smaller) == 0
    assert compare_versions(larger, larger) == 0


@pytest.mark.parametrize("text", ["", ":1.0", "1.0-", "1:-1"])
def test_parse_rejects(text):
    with pytest.raises(ValueError):
        parse_version(text)


def test_epoch_and_revision_parse():
    v = parse_version("2:1.2.3-4")
    assert (v.epoch, v.upstream, v.revision) == (2, "1.2.3", "4")
    assert str(v) == "2:1.2.3-4"
    assert parse_version("1.2").revision == "0"


@pytest.mark.parametrize(
    "version,op,target,expected",
    [
        ("1.5", ">=", "1.5", True),
        ("1.5", ">>", "1.5", False),
        ("1.5", "=", "1.5", True),
        ("1.0~rc1", "<", "1.0", True),
        ("2:1.0", ">>", "9:0.1", False),
        ("1.10", "<<", "1.9", False),
        ("1.10", "<=", "1.10", True),
        ("1.10", None, None, True),
    ],
)
def test_satisfies_relation(version, op, target, expected):
    assert satisfies_relation(version, op, target) is expected


def test_unknown_operator():
    with pytest.raises(ValueError):
        satisfies_relation("1.0", "!=", "1.0")
