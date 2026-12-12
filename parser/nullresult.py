"""Whether a MEOS function's answer can be absent, read from the PG wrapper.

A C return type says what a value LOOKS like; it never says whether there is
one.  ``bool tbool_value_at_timestamptz(..., bool *value)`` returns a value and
a flag, ``Temporal *temporal_at_timestamptz(...)`` returns a pointer that may be
NULL, and nothing in either signature distinguishes "no answer here" from "the
answer is false".  Every binding needs that distinction, and without it each one
invents a convention: a nullable in one, an exception in another, a zero value
and a crash in a third.

The PostgreSQL wrapper already states it.  Each wrapper guards
``PG_RETURN_NULL()`` with the condition under which the answer is absent, and
that guard is a TOKEN rather than prose:

    if (! result)                    a null pointer -- no value was produced
    if (! found)                     an out-parameter reporting absence itself
    if (result == DBL_MAX)           the distance sentinel
    if (result < 0)                  a three-valued predicate answering unknown
    if (count == 0)                  an empty array

So the fact is derived, never inferred from a name or a group: the wrapper is
the SQL contract, and this reads it.  The chain is the one ``parser.sqlfn``
already builds -- a MEOS function names its wrapper through ``@csqlfn``, and
``mdbC`` carries that name -- so nothing new is joined here.

``PG_ARGISNULL`` guards are EXCLUDED.  Those propagate a null ARGUMENT, which is
a statement about the input (already carried by ``shape.nullable``) rather than
about whether an answer exists.  Counting them would report a function as
absence-capable because its caller may pass nothing.  For the same reason a
guard reading the raw arguments (``PG_GETARG_*``) is excluded: a wrapper that
answers NULL early, before the MEOS call, for a case the MEOS function itself
answers with its absence states nothing new, and reading it first would hide the
result guard below it.

Adds ``shape.nullableResult`` -- the guard text -- to every function whose
wrapper carries one.  Its ABSENCE is as meaningful as its presence: a wrapper
with no ``PG_RETURN_NULL`` always produces a value.
"""
from __future__ import annotations

import re
from pathlib import Path

from parser.sqlfn import _CELL_IDS
from parser.typescope import read_bodies

_RETURN_NULL = re.compile(r"\bPG_RETURN_NULL\s*\(\s*\)")
_IF_OPEN = re.compile(r"\bif\s*\(")
# A guard on the arguments says nothing about whether an answer exists: an
# argument-null guard, and a shortcut reading the raw argument datums before the
# MEOS call, such as `if (temporal_slices_share_no_time(PG_GETARG_DATUM(0),
# PG_GETARG_DATUM(1)))`, whose case the MEOS function answers with its own
# absence, stated by the guard on its result below, and a check of the validity
# of the arguments, such as `if (! ensure_valid_tnumber_tbox(temp, box))` before
# the `if (none)` of NAD_tnumber_tbox, on which MEOS raises.
_ARGISNULL = re.compile(r"\bPG_ARGISNULL\b|\bPG_GETARG_|\bensure_\w+\s*\(")
# How far above a PG_RETURN_NULL its guard may sit.  The guards in the tree are
# on the line before or, when the condition wraps, two or three lines above; a
# wider window would start attributing an unrelated earlier `if`.
_LOOKBACK = 4
# A wrapper that states no guard of its own hands `fcinfo` to a shared helper
# that does. The helper is named in the body, so the hop is read rather than
# guessed.
_DELEGATES = re.compile(r"^\s*return\s+(\w+)\s*\(\s*fcinfo\b", re.M)
# Chains are one or two deep in the tree; the cap keeps a malformed source from
# walking forever, and the visited set already stops a cycle.
_MAX_HOPS = 4


def _guard_for(lines: list[str], at: int) -> str | None:
    """The `if` condition guarding the PG_RETURN_NULL on line ``at``."""
    for back in range(0, _LOOKBACK + 1):
        i = at - back
        if i < 0:
            break
        if _IF_OPEN.search(lines[i]):
            guard = " ".join(part.strip() for part in lines[i:at + 1])
            guard = guard[_IF_OPEN.search(guard).start():]
            guard = guard.split("PG_RETURN_NULL")[0].strip()
            return re.sub(r"\s+", " ", guard) or None
    return None


def _own_guard(body: str) -> str | None:
    """The absence guard written in this body, ignoring argument-null checks."""
    lines = body.split("\n")
    for n, line in enumerate(lines):
        if not _RETURN_NULL.search(line):
            continue
        guard = _guard_for(lines, n)
        if guard is None or _ARGISNULL.search(guard):
            continue
        return guard
    return None


def _guard_through(name: str, bodies: dict[str, str]) -> str | None:
    """The guard for ``name``, following the helper it hands ``fcinfo`` to.

    A THIRD of the wrappers state no guard of their own because they delegate:
    ``Temporal_at_timestamptz`` is one line, ``return
    Temporal_restrict_timestamptz(fcinfo, REST_AT);``, and the PG_RETURN_NULL
    sits in that shared helper.  Reading only the wrapper reports those as
    always producing a value -- which is exactly backwards for the restriction
    family, the one whose answer is absent most often.

    The chase is bounded and cycle-safe: a body naming itself, or a ring of
    helpers, ends the walk rather than looping.
    """
    seen: set[str] = set()
    while name and name not in seen and len(seen) <= _MAX_HOPS:
        seen.add(name)
        body = bodies.get(name)
        if body is None:
            return None
        guard = _own_guard(body)
        if guard is not None:
            return guard
        m = _DELEGATES.search(body)
        name = m.group(1) if m else None
    return None


def extract_null_results(mdb_src: str | Path) -> dict[str, str]:
    """Return ``{wrapper: guard}`` for every PG wrapper that can answer NULL."""
    bodies, _ = read_bodies(Path(mdb_src).parent)
    out: dict[str, str] = {}
    for name in bodies:
        guard = _guard_through(name, bodies)
        if guard:
            out[name] = guard
    return out


# A guard that tests the state an aggregate carries between rows states no
# absence of the answer: a transition function always answers its state, and an
# empty SQL array is answered NULL by the wrapper before MEOS is called.
_NOT_AN_ABSENCE = re.compile(
    r"^if \(\s*!?\s*state\s*\)|^if \(\s*count\s*==\s*0\s*\)")
# A guard on a number that reads its sign: the three-valued predicates and the
# distances answer -1 where they have no answer.
_NEGATIVE = re.compile(r"^if \(\s*(result|r)\s*<\s*0(\.0)?\s*\)$|^if \(\s*none\s*\)$")
_SIGNED = {"int", "int8_t", "int16_t", "int32_t", "int64_t", "double", "float"}
# A guard on a cell identifier that reads it as 0: no grid has a cell 0 (H3 calls
# it H3_NULL, a quadbin 0 has no header, an S2 cell 0 no trailing bit).
_ZERO = re.compile(r"^if \(\s*(!\s*\w+|\w+\s*==\s*(\([A-Za-z0-9_]+\)\s*)?0)\s*\)$")
# A guard on an SRID that reads it as SRID_INVALID, the SRID above every reference
# system that the macro of the same name in the catalog states.
_INVALID = re.compile(r"^if \(\s*\w+\s*==\s*SRID_INVALID\s*\)$")


def no_answer(func: dict, guard: str) -> str | None:
    """How a public MEOS function states that it has no answer.

    ``null`` where it returns a pointer, ``false`` where it returns a ``bool``
    and writes its value through an out-parameter, ``negative`` where it
    returns a signed number and answers -1, ``zero`` where it returns a cell
    identifier of #_CELL_IDS and answers 0, ``invalid`` where it returns an
    SRID and answers ``SRID_INVALID``, with #meos_errno unset in each
    case and an error setting it.  ``None`` where the guard states no absence
    (an argument check, an aggregate's state) or states one no encoding here
    names.  The return is read as #attach_counted_array_returns reads it, the
    ``canonical`` member of ``returnType``.
    """
    if _NOT_AN_ABSENCE.search(guard):
        return None
    ret = (func.get("returnType", {}).get("canonical") or "").replace(
        "const ", "").strip()
    outs = (func.get("shape") or {}).get("outParams") or []
    if ret.endswith("*"):
        return "null"
    if ret == "bool" and outs:
        return "false"
    if ret in _SIGNED and _NEGATIVE.search(guard):
        return "negative"
    if func.get("returnType", {}).get("typedef") in _CELL_IDS and _ZERO.search(guard):
        return "zero"
    if ret in _SIGNED and _INVALID.search(guard):
        return "invalid"
    return None


# The comparison each scalar encoding of #no_answer reads its result by, with
# the value either a number or the name of the macro whose value it is.
_NO_ANSWER_TESTS = {
    "negative": ("<", 0),
    "zero": ("==", 0),
    "invalid": ("==", "SRID_INVALID"),
}


def no_answer_test(enc: str, macros: dict) -> dict | None:
    """The test a binding applies to a result of encoding ``enc`` to read it
    as no answer: ``{"op": "<" | "==", "value": <int>}``, the value evaluated,
    a macro's taken from ``macros`` (name to value, as #extract_macro states
    them), so a binding compares and decodes no label.  ``None`` for ``null``
    and ``false``, which a binding reads off the pointer or the ``bool`` it
    returns, and where the macro of an encoding is absent: the source-tree
    headers state no ``SRID_INVALID``, which MobilityDB's CMake splices into
    the installed ``meos_geo.h`` alone.
    """
    test = _NO_ANSWER_TESTS.get(enc)
    if test is None:
        return None
    op, value = test
    if isinstance(value, str):
        if value not in macros:
            return None
        value = macros[value]
    return {"op": op, "value": value}


def attach_null_result(idl, mdb_src):
    """Record, per function, the guard under which its SQL answer is absent,
    and the encoding #no_answer reads the MEOS function to state it by.

    Returns ``(idl, n, unstated)``: ``n`` the number of functions given
    ``shape.nullableResult``, ``unstated`` the names of those whose guard
    states an absence no encoding of #no_answer names.
    """
    guards = extract_null_results(mdb_src)
    macros = {m["name"]: m["value"] for m in idl.get("macros", [])}
    n = 0
    unstated = []
    for f in idl.get("functions", []):
        wrapper = f.get("mdbC")
        if not wrapper:
            continue
        guard = guards.get(wrapper)
        if not guard:
            continue
        shape = f.setdefault("shape", {})
        shape["nullableResult"] = guard
        n += 1
        enc = no_answer(f, guard)
        if enc:
            shape["noAnswer"] = enc
            test = no_answer_test(enc, macros)
            if test:
                shape["noAnswerTest"] = test
        elif not _NOT_AN_ABSENCE.search(guard):
            unstated.append(f["name"])
    return idl, n, unstated
