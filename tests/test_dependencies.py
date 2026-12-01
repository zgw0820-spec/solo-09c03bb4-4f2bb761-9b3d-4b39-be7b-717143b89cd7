"""Tests for deb822 dependency/Provides parsing."""

import pytest

from app.dependencies import parse_provides, parse_relations


def test_simple_conjunction():
    groups = parse_relations("libc6 (>= 2.34), libssl3 (>= 3.0.0)")
    assert len(groups) == 2
    assert groups[0].alternatives[0].name == "libc6"
    assert groups[0].alternatives[0].op == ">="
    assert groups[0].alternatives[0].version == "2.34"
    assert groups[1].alternatives[0].name == "libssl3"


def test_alternatives():
    groups = parse_relations("libssl3 (>= 3.0.0) | libtls2 (>= 2.8.0)")
    assert len(groups) == 1
    names = [a.name for a in groups[0].alternatives]
    assert names == ["libssl3", "libtls2"]
    assert groups[0].alternatives[1].op == ">="


def test_unversioned_and_arch_qualifiers():
    groups = parse_relations("python3:any, libc6:amd64")
    assert groups[0].alternatives[0].arch_qualifier == "any"
    assert groups[0].alternatives[0].is_arch_independent
    assert groups[1].alternatives[0].arch_qualifier == "amd64"


def test_arch_restrictions():
    groups = parse_relations("fakepkg [amd64], other [!amd64], third [linux-any]")
    rel = groups[0].alternatives[0]
    assert rel.applies_on_arch("amd64", frozenset())
    assert not rel.applies_on_arch("arm64", frozenset())
    neg = groups[1].alternatives[0]
    assert not neg.applies_on_arch("amd64", frozenset())
    assert neg.applies_on_arch("arm64", frozenset())
    wild = groups[2].alternatives[0]
    assert wild.applies_on_arch("linux-amd64", frozenset())
    assert not wild.applies_on_arch("kfreebsd-amd64", frozenset())


def test_foreign_archs():
    groups = parse_relations("libc6:arm64 [arm64]")
    rel = groups[0].alternatives[0]
    assert rel.applies_on_arch("amd64", frozenset({"arm64"}))
    assert not rel.applies_on_arch("amd64", frozenset())


def test_comments_and_empties():
    assert parse_relations("") == []
    assert parse_relations(None) == []
    groups = parse_relations("libc6 # inline comment, ")
    assert len(groups) == 1
    assert groups[0].alternatives[0].name == "libc6"


def test_bad_relation():
    with pytest.raises(ValueError):
        parse_relations("not a package!")


def test_provides():
    prov = parse_provides("metric-agent (= 0.9.1), mail-transport-agent")
    assert prov == {"metric-agent": "0.9.1", "mail-transport-agent": None}
    assert parse_provides(None) == {}
