"""Debian version comparison, following the dpkg ``verrevcmp`` algorithm.

Reference: dpkg source ``dpkg/lib/dpkg/version.c`` and the Debian Policy
Manual section "Version".  A version is ``[epoch:]upstream[-revision]``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_EPOCH_RE = re.compile(r"^(\d+):(.+)$")


@dataclass(frozen=True)
class DpkgVersion:
    epoch: int
    upstream: str
    revision: str

    def __str__(self) -> str:
        s = f"{self.epoch}:" if self.epoch else ""
        return f"{s}{self.upstream}-{self.revision}"


def parse_version(text: str) -> DpkgVersion:
    text = text.strip()
    if not text:
        raise ValueError("empty version string")
    if text.startswith(":") or text.endswith(":"):
        raise ValueError(f"invalid version {text!r}: malformed epoch")
    epoch = 0
    rest = text
    m = _EPOCH_RE.match(text)
    if m:
        epoch = int(m.group(1))
        rest = m.group(2)
    if "-" in rest:
        upstream, revision = rest.rsplit("-", 1)
    else:
        upstream, revision = rest, "0"
    if not upstream:
        raise ValueError(f"invalid version {text!r}: empty upstream version")
    if not revision:
        raise ValueError(f"invalid version {text!r}: empty revision")
    return DpkgVersion(epoch=epoch, upstream=upstream, revision=revision)


def _order(ch: str) -> int:
    """Character ordering used by dpkg inside the non-digit part of a chunk."""
    if ch == "~":
        return -1
    if ch.isalpha():
        return ord(ch)
    # Dots (and any other non-alphanumerics) are skipped entirely by dpkg;
    # end-of-string and a digit boundary compare as 0, i.e. before letters.
    return ord(ch) + 256


def _verrevcmp(a: str, b: str) -> int:
    """Compare the upstream/revision portion of two Debian versions.

    Direct port of dpkg's ``verrevcmp``: alternate non-digit and digit runs;
    ``~`` sorts before everything (including end of string), letters sort
    after end of string, dots are skipped, numeric runs compare as integers.
    """
    ia = ib = 0
    while ia < len(a) or ib < len(b):
        first_diff = 0
        while (
            ia < len(a) and not a[ia].isdigit()
        ) or (ib < len(b) and not b[ib].isdigit()):
            ac = _order(a[ia]) if ia < len(a) and not a[ia].isdigit() else 0
            bc = _order(b[ib]) if ib < len(b) and not b[ib].isdigit() else 0
            if ac != bc:
                return -1 if ac < bc else 1
            ia += 1
            ib += 1
            # dpkg skips '.' and other non-alphanumeric characters outright.
            while ia < len(a) and not a[ia].isalnum() and a[ia] != "~":
                ia += 1
            while ib < len(b) and not b[ib].isalnum() and b[ib] != "~":
                ib += 1
        na = nb = 0
        while ia < len(a) and a[ia].isdigit():
            na = na * 10 + int(a[ia])
            ia += 1
        while ib < len(b) and b[ib].isdigit():
            nb = nb * 10 + int(b[ib])
            ib += 1
        if na != nb:
            return -1 if na < nb else 1
        if first_diff:
            return first_diff
    return 0


def compare_versions(a: str, b: str) -> int:
    """Return -1/0/1 for Debian version strings a vs b (dpkg semantics)."""
    va, vb = parse_version(a), parse_version(b)
    if va.epoch != vb.epoch:
        return -1 if va.epoch < vb.epoch else 1
    c = _verrevcmp(va.upstream, vb.upstream)
    if c:
        return c
    return _verrevcmp(va.revision, vb.revision)


_RELATION_OPS = {
    "<<": lambda c: c < 0,
    "<=": lambda c: c <= 0,
    "=": lambda c: c == 0,
    ">=": lambda c: c >= 0,
    ">>": lambda c: c > 0,
    # Normalised spellings accepted by dpkg too.
    "<": lambda c: c < 0,
    ">": lambda c: c > 0,
    "==": lambda c: c == 0,
}


def satisfies_relation(version: str, op: str | None, target: str | None) -> bool:
    """Whether *version* satisfies a relation such as ``>= 1.2-3``."""
    if not op or not target:
        return True
    op = op.strip()
    if op not in _RELATION_OPS:
        raise ValueError(f"unsupported relation operator {op!r}")
    return _RELATION_OPS[op](compare_versions(version, target.strip()))
