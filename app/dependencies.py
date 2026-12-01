"""Parsing of Debian dependency relationship strings (deb822 syntax).

Handles:
* comma-separated conjunction items and ``|``-separated alternatives;
* version constraints (``(>= 1.0)`` and friends);
* architecture qualifiers (``:any`` / ``:native`` / explicit arch);
* architecture restrictions (``[!linux-any]`` ...);
* rest-of-line ``#`` comments and line continuation (used by the caller).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_REL_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9+.\-]*)"  # package name
    r"(?::([A-Za-z0-9][A-Za-z0-9\-]*))?"  # optional :arch qualifier
    r"(?:\s*\(\s*([<>=]+)\s*([^()\s]+)\s*\))?"  # optional (op version)
    r"(?:\s*\[([^\]]*)\])?"  # optional arch restriction list
    r"\s*$"
)


@dataclass(frozen=True)
class Relation:
    """A single dependency target, e.g. ``libc6 (>= 2.31)``."""

    name: str
    op: str | None = None
    version: str | None = None
    arch_qualifier: str | None = None
    arch_restrictions: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_arch_independent(self) -> bool:
        return self.arch_qualifier == "any"

    def applies_on_arch(self, arch: str, foreign_archs: frozenset[str]) -> bool:
        """Evaluate the ``[...]`` arch restriction for a given host."""
        enabled = {arch, *foreign_archs}
        for token in self.arch_restrictions:
            negated = token.startswith("!")
            name = token.lstrip("!")
            # Only the common "name" / "!name" tokens are needed; wildcard
            # tuples such as linux-any are treated as matching any linux arch.
            if name.endswith("-any"):
                match = arch.split("-")[0] == name.split("-")[0]
            else:
                match = name in enabled
            if (not negated and not match) or (negated and match):
                return False
        return True


@dataclass(frozen=True)
class DependencyGroup:
    """One comma-separated item: a set of ``|`` alternatives (pick one)."""

    alternatives: tuple[Relation, ...]


def parse_relations(text: str | None) -> list[DependencyGroup]:
    if not text:
        return []
    groups: list[DependencyGroup] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        alts: list[Relation] = []
        for raw in chunk.split("|"):
            raw = raw.split("#", 1)[0].strip()
            if not raw:
                continue
            m = _REL_RE.match(raw)
            if not m:
                raise ValueError(f"unparseable dependency relation: {raw!r}")
            name, qualifier, op, version, restrictions = m.groups()
            arch_restrictions: tuple[str, ...] = ()
            if restrictions:
                arch_restrictions = tuple(restrictions.split())
            alts.append(
                Relation(
                    name=name,
                    op=op,
                    version=version,
                    arch_qualifier=qualifier,
                    arch_restrictions=arch_restrictions,
                )
            )
        if alts:
            groups.append(DependencyGroup(tuple(alts)))
    return groups


def parse_provides(text: str | None) -> dict[str, str | None]:
    """Parse a Provides field into ``{virtual_name: version_or_None}``."""
    result: dict[str, str | None] = {}
    if not text:
        return result
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = _REL_RE.match(chunk)
        if not m:
            raise ValueError(f"unparseable provides relation: {chunk!r}")
        name, _qual, _op, version, _restr = m.groups()
        result[name] = version
    return result
