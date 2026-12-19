"""State the readable name of each ever, always and temporal member of the object model.

The first letter of a comparison or a spatial relationship of a temporal value says how its
condition is read over time (chapter 18 of the MobilityDB manual): ``e`` reads ever, ``a``
always and ``t`` temporal, as in ``eLessThan``, ``aIntersects`` and ``tDwithin``. A
programming-language binding offers, beside the method of that name, a method spelling the
reading out, and each member of the object model taking such a name gains

    readableName: "everLessThan"   (eLessThan)
    readableName: "alwaysIntersects"   (aIntersects)
    readableName: "temporalDwithin"   (tDwithin)

so a binding emits it from the catalog, as it emits ``ooName``, and keeps no rule of its own.

The rule reads the names alone. ``e`` and ``a`` are no family prefix, so every member named
``e<Stem>`` or ``a<Stem>`` reads ever or always. ``t`` is also the family prefix of a temporal
value (``tAdd``, ``tMax``, ``tDistance``), so a member named ``t<Stem>`` reads temporal only
when the object model also names a member ``e<Stem>`` or ``a<Stem>``: ``tEqual`` beside
``eEqual``, never ``tAdd``.

This adds one field to entries the catalog already holds, as #attach_enum_text of
parser/enumtext.py adds ``text`` to an enumeration.
"""

from __future__ import annotations

import re

# The reading of each prefix, as chapter 18 states it
READINGS = {"e": "ever", "a": "always", "t": "temporal"}

_NAME = re.compile(r"^([eat])([A-Z]\w*)$")


def _members(idl: dict):
    """Every method and operator of every class of the object model."""
    for cls in ((idl.get("objectModel") or {}).get("classes") or {}).values():
        for kind in ("methods", "operators"):
            yield from cls.get(kind) or []


def readable_name(oo_name: str, ever_stems: set[str]) -> str | None:
    """The readable name of a member name, None when the name takes no reading."""
    m = _NAME.match(oo_name or "")
    if m is None:
        return None
    prefix, stem = m.groups()
    if prefix == "t" and stem not in ever_stems:
        return None
    return READINGS[prefix] + stem


def attach_readable_names(idl: dict) -> tuple[dict, int]:
    """Give each ever, always and temporal member its ``readableName``; answers the count."""
    ever_stems = set()
    for e in _members(idl):
        m = _NAME.match(e.get("ooName") or "")
        if m and m.group(1) in "ea":
            ever_stems.add(m.group(2))
    n = 0
    for e in _members(idl):
        e.pop("readableName", None)
        name = readable_name(e.get("ooName"), ever_stems)
        if name:
            e["readableName"] = name
            n += 1
    return idl, n
