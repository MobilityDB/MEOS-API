"""Who owns a MEOS value, read from what MEOS states.

A binding that holds a MEOS value must know when to release it and how; a rule each
binding writes for itself drifts from MEOS and from the other bindings. Every fact here is
one MEOS states in its C declarations or in the structure of its Doxygen, never prose:

- **The result of a function returning a pointer.** A ``const``-qualified result points into
  a value or into static storage and is never released (``"borrowed"``): the names
  #interptype_name answers, the schema #meos_pc_schema_xml answers. Any other pointer result
  is a new value the caller owns (``"caller"``).
- **How a caller-owned result is released** (``releasedBy``). MEOS tags the argument a call
  frees ``@freed`` inside its ``@param`` entry, and MobilityDB's check_freed_params.py holds
  the tag to the code. A public ``void`` function whose only pointer parameter is ``@freed``
  releases that type: #rtree_free, #geomval_arr_free with its count. A type stated by more
  than one such function (#meos_array_destroy beside #meos_array_destroy_free) has no single
  releaser and is reported. Any other result is released by ``free``.
- **A parameter the call takes over or modifies** (``params[].ownership``). A ``@freed``
  argument is taken by the call (``"freed"``): the final function of an aggregate frees its
  state, which must not be released after it. MEOS documents an argument a call may modify as
  ``@param[in,out]``: when the function returns a value of the same type, the result
  replaces the argument (``"replaced"``), which must not be used or released after the
  call (#temporal_append_tinstant, the transition functions of the aggregates); otherwise
  the call modifies the argument in place and the caller keeps it (``"mutated"``), as
  #reachabilitystate_close keeps its state until #reachabilitystate_free.
"""
from __future__ import annotations

import re
from pathlib import Path

from parser.nullable import _PARAM
from parser.outparam import _FUNC, doxygen_sources

# The @freed tag inside a @param entry, of the argument the call frees.
_FREED = re.compile(r'(?<![\w@])@freed\b')


def _bare(ctype: str) -> str:
    """A pointer type without its qualifiers and spacing (``struct RTree *``)."""
    return " ".join(ctype.replace("const ", "").split())


def _is_pointer(ctype: str) -> bool:
    return "*" in ctype


def extract_param_directions(meos_root: str | Path) -> dict[str, dict[str, set[str]]]:
    """Return ``{function: {"inout": {parameter}, "freed": {parameter}}}``: the parameters
    MEOS documents as ``@param[in,out]`` and those whose entry carries ``@freed``, read by
    the @param reader #extract_nullable shares."""
    out: dict[str, dict[str, set[str]]] = {}
    for f in doxygen_sources(meos_root):
        txt = Path(f).read_text(errors="ignore")
        for m in _FUNC.finditer(txt):
            for pm in _PARAM.finditer(m.group("doc")):
                kinds = []
                if pm.group("dir").replace(" ", "") == "in,out":
                    kinds.append("inout")
                if _FREED.search(pm.group("desc")):
                    kinds.append("freed")
                for p in (n.strip() for n in pm.group("names").split(",")):
                    for k in kinds:
                        if p:
                            out.setdefault(m.group("name"), {}).setdefault(k, set()).add(p)
    return out


def releasers(idl: dict, directions: dict) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Return ``({pointer type: function}, {pointer type: [functions]})``: the type each
    ``void`` function whose only pointer parameter is ``@freed`` releases, and the types
    stated by more than one such function, which no single one releases. The tag alone
    decides: MEOS writes it in public entries only, which check_freed_params.py reads, and
    the catalog attaches no ``api`` before this runs."""
    found: dict[str, list[str]] = {}
    for f in idl["functions"]:
        if f["returnType"]["canonical"].strip() != "void":
            continue
        pointers = [p for p in f.get("params") or [] if _is_pointer(p["canonical"])]
        freed = directions.get(f["name"], {}).get("freed", set())
        if len(pointers) == 1 and pointers[0]["name"] in freed:
            found.setdefault(_bare(pointers[0]["canonical"]), []).append(f["name"])
    single = {t: fns[0] for t, fns in found.items() if len(fns) == 1}
    several = {t: sorted(fns) for t, fns in found.items() if len(fns) > 1}
    return single, several


def attach_ownership(idl: dict, meos_root: str | Path) -> tuple[dict, dict]:
    """Record, per function, the ownership of its pointer result (``ownership``), the
    function releasing it when MEOS states one (``releasedBy``), and the ownership of each
    ``@freed`` or ``@param[in,out]`` pointer parameter (``params[].ownership``). Returns
    ``(idl, counts)``, the types stated by more than one releaser under ``several``."""
    directions = extract_param_directions(meos_root)
    release, several = releasers(idl, directions)
    counts = {"caller": 0, "borrowed": 0, "releasedBy": 0, "freed": 0, "replaced": 0,
              "mutated": 0, "several": several}
    for f in idl["functions"]:
        rt = f["returnType"]
        if _is_pointer(rt["canonical"]):
            if rt["c"].strip().startswith("const"):
                f["ownership"] = "borrowed"
                counts["borrowed"] += 1
            else:
                f["ownership"] = "caller"
                counts["caller"] += 1
                by = release.get(_bare(rt["canonical"]))
                if by:
                    f["releasedBy"] = by
                    counts["releasedBy"] += 1
        d = directions.get(f["name"], {})
        for p in f.get("params") or []:
            if not _is_pointer(p["canonical"]):
                continue
            if p["name"] in d.get("freed", ()):
                p["ownership"] = "freed"
            elif p["name"] in d.get("inout", ()):
                same = _bare(p["canonical"]) == _bare(rt["canonical"])
                p["ownership"] = "replaced" if same else "mutated"
            else:
                continue
            counts[p["ownership"]] += 1
    return idl, counts
