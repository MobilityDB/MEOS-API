"""Who owns a MEOS value, read from what MEOS states.

A binding that holds a MEOS value must know when to release it and how; a rule each
binding writes for itself drifts from MEOS and from the other bindings. Every fact here is
one MEOS states in its C declarations or in the structure of its Doxygen, never prose:

- **The result of a function returning a pointer.** A ``const``-qualified result points into
  a value or into static storage and is never released (``"borrowed"``): the names
  #interptype_name answers, the schema #meos_pc_schema_xml answers. So is a result whose
  ``@return`` entry ends with ``@borrowed``, one MEOS keeps and destroys itself that C cannot
  state ``const`` (the PROJ context #meos_proj_get_context answers, which every PROJ function
  takes mutable). Any other pointer result is a new value the caller owns (``"caller"``).
- **How a caller-owned result is released** (``releasedBy``). MEOS tags the argument a call
  frees ``@freed`` inside its ``@param`` entry, and MobilityDB's check_freed_params.py holds
  the tag to the code. A public ``void`` function whose only pointer parameter is ``@freed``
  releases that type: #rtree_free, #geomval_arr_free with its count. A type stated by more
  than one such function (#meos_array_destroy beside #meos_array_destroy_free) has no single
  releaser and is reported, unless each is the ``free`` of a family of functions
  (#tspatial_stats_free beside #geo_stats_free): a result of a family is then released by the
  function of that family (#family_releaser).
- **What releases a caller-owned result** (``release``). The function stated by
  ``releasedBy`` when it takes the pointer alone; otherwise, when the value is one
  allocation, the function MEOS states as freeing any memory it returns, a one-pointer
  ``void`` function whose ``void *`` argument is ``@freed`` (#meos_free, which calls the
  free function of the allocator #meos_initialize_allocator installs), or ``"free"`` for a
  MEOS that states none. One allocation is a type MEOS states as no struct (a varlena such
  as ``GSERIALIZED`` or ``text``) or a struct none of whose members is a pointer, its body
  read from the headers under ``meos_root`` (a pose, a point cloud patch, a raquet), which
  the installed headers declare opaque, or a struct with no body whose flat memory image a
  public ``_copy`` duplicates and a public ``_mem_size`` sizes (a raster, #flat_images). A
  result holding pointers (a skip list), any other struct with no body, a ``void *``, an
  array (a ``**`` result or the catalog's ``shape.arrayReturn``, read as views into it) and a
  releaser taking a count beside the pointer state no ``release``: no rule frees them whole.
- **A parameter the call takes over or modifies** (``params[].ownership``). A ``@freed``
  argument is taken by the call (``"freed"``): the final function of an aggregate frees its
  state, which must not be released after it. MEOS documents an argument a call may modify as
  ``@param[in,out]``: when the function returns a value of the same type, the result
  replaces the argument (``"replaced"``), which must not be used or released after the
  call (#temporal_append_tinstant, the transition functions of the aggregates); otherwise
  the call modifies the argument in place and the caller keeps it (``"mutated"``), as
  #reachabilitystate_close keeps its state until #reachabilitystate_free.
- **When the call takes the parameter over** (``params[].ownershipWhen``). ``@freed{expand}``
  names the ``bool`` parameter the call frees the argument on: #temporal_append_tinstant
  answers a value that replaces its argument when ``expand`` is true and the call succeeds;
  otherwise the caller keeps the argument and releases it beside the result. The field stands
  beside ``"freed"`` or ``"replaced"``, the latter for a ``@param[in,out]`` argument of a
  function returning a pointer, whichever subtype of its type the result is
  (#tsequence_append_tinstant answers a ``Temporal *``). Without the field the ownership
  holds at every call.
- **A parameter the result reads** (``params[].ownership`` ``"borrowed"``). A ``@borrowed``
  tag inside a ``@param`` entry marks an argument the value the call makes stores and
  reads until it is released: the caller keeps the argument and releases it no sooner than
  the result, as the cursor #rtree_nn_cursor_open answers reads its tree until
  #rtree_nn_cursor_close. MobilityDB's check_freed_params.py holds the tag to the code.
- **A value the call writes through a pointer** (``params[].ownership`` ``"caller"``). The
  value a ``T **`` output parameter answers follows the rule of a result: a pointer that is
  not ``const`` is a new value the caller owns once the call succeeds, as the one
  #ttext_value_n writes, and ``params[].releasedBy`` and ``params[].release`` state how it is
  released (#attach_output_ownership). The arrays of ``shape.outputArrays`` are the
  ``release`` of no single value and state none.
"""

from __future__ import annotations

import re
from pathlib import Path

from parser.nullable import _PARAM
from parser.outparam import _FUNC, doxygen_sources

# The @freed tag inside a @param entry, of the argument the call frees, with the bool
# parameter it is freed on when the tag names one (@freed{expand}).
_FREED = re.compile(r"(?<![\w@])@freed\b(?:\{(?P<when>\w+)\})?")
# The @return entry of a Doxygen block, up to the next command, and the @borrowed tag ending it.
_RETURN = re.compile(r"@returns?\b(?P<desc>.*?)(?=\n\s*\*?\s*@\w|\Z)", re.S)
_BORROWED = re.compile(r"(?<![\w@])@borrowed\b")


def _bare(ctype: str) -> str:
    """A pointer type without its qualifiers and spacing (``struct RTree *``)."""
    return " ".join(ctype.replace("const ", "").split())


def _is_pointer(ctype: str) -> bool:
    return "*" in ctype


# A struct body in the headers: `struct Name { ... };` or `typedef struct [Tag] { ... } Name;`.
_STRUCT = re.compile(r"\bstruct\s+(\w+)\s*\{(?P<body>[^{}]*)\}\s*;")
_TYPEDEF = re.compile(r"\btypedef\s+struct\s*(\w*)\s*\{(?P<body>[^{}]*)\}\s*(\w+)\s*;")
_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)


def _flat(body: str) -> bool:
    """Whether no member of a struct body is a pointer (a function pointer included)."""
    return not any("*" in m or "(" in m for m in body.split(";") if m.strip())


def struct_layouts(meos_root: str | Path) -> dict[str, bool]:
    """Return ``{struct: one allocation}`` for every struct body MEOS defines: in the files
    #doxygen_sources lists (the vendored ``pgtypes/`` tree defines ``NumericData`` in its
    ``numeric.c``) and in the headers beside them. One allocation when no member is a
    pointer. A body with a nested brace is not read, and its struct is left to the catalog."""
    out: dict[str, bool] = {}
    root = Path(meos_root)
    files = doxygen_sources(meos_root)
    for tree in (root / "src", root.parent / "pgtypes"):
        files += sorted(str(f) for f in tree.rglob("*.h"))
    for f in files:
        txt = _COMMENT.sub("", Path(f).read_text(errors="ignore"))
        for m in _TYPEDEF.finditer(txt):
            for name in (m.group(3), m.group(1)):
                if name:
                    out.setdefault(name, _flat(m.group("body")))
        for m in _STRUCT.finditer(txt):
            out.setdefault(m.group(1), _flat(m.group("body")))
    return out


# A C scalar type, whose value is one allocation however many of them a buffer holds.
_SCALAR = re.compile(
    r"^(?:(?:un)?signed )?(?:char|short|int|long|long long|float|double|bool|_Bool"
    r"|u?int(?:8|16|32|64)_t|size_t|u?intptr_t)$"
)


def _base(ctype: str) -> str:
    """A type without its qualifiers, its ``struct`` keyword and its pointer (``Pose``), as
    #_bare keeps the pointer of one."""
    return " ".join(ctype.replace("const ", "").replace("struct ", "").replace("*", "").split())


def _resolutions(name: str, typedefs: dict[str, str]) -> list[str]:
    """The name and the names the catalog's ``typedefs`` resolve it to, in order
    (``text``, ``varlena``). The parser has no resolver of its own through ``typedefs``: the
    one a binding writes is JMEOS's FunctionsGenerator.resolveTypedef, which this mirrors."""
    out = [name]
    while out[-1] in typedefs and len(out) < 8:
        nxt = _base(typedefs[out[-1]])
        if nxt in out:
            break
        out.append(nxt)
    return out


def flat_images(functions: list[dict]) -> set[str]:
    """The types a public ``T *f(const T *)`` named ``_copy`` duplicates and a public
    ``int f(const T *)`` named ``_mem_size`` sizes: a value is the bytes of its flat memory
    image, one allocation, the pair #_image of parser/codecs.py states as ``image``."""
    copied, sized = set(), set()
    for f in functions:
        params = f.get("params") or []
        if len(params) != 1 or params[0]["canonical"].count("*") != 1:
            continue
        base = _base(params[0]["canonical"])
        ret = f["returnType"]["canonical"]
        if f["name"].endswith("_copy") and ret.count("*") == 1 and _base(ret) == base:
            copied.add(base)
        elif f["name"].endswith("_mem_size") and ret == "int":
            sized.add(base)
    return copied & sized


def result_release(
    f: dict,
    layouts: dict[str, bool],
    structs: dict[str, list],
    arity: dict[str, int],
    typedefs: dict[str, str],
    whole: str = "free",
    images: frozenset[str] | set[str] = frozenset(),
) -> str | None:
    """The function releasing the caller-owned result of ``f`` whole, ``whole`` for a value
    that is one allocation, or None."""
    canonical = " ".join(f["returnType"]["canonical"].split())
    if canonical.count("*") != 1 or canonical.replace(" ", "") == "void*":
        return None
    if (f.get("shape") or {}).get("arrayReturn"):
        return None
    by = f.get("releasedBy")
    if by:
        return by if arity.get(by) == 1 else None
    base = _base(canonical)
    if base in images and base not in layouts:
        return whole
    for name in _resolutions(base, typedefs):
        if name == "varlena" or _SCALAR.match(name):
            return whole
        if name in layouts:
            return whole if layouts[name] else None
        if name in structs:
            fields = structs[name]
            return whole if fields and not any("*" in x.get("canonical", "") for x in fields) else None
    # A type MEOS states nothing of (a library's own context or patch) has no known release.
    return None


def extract_param_directions(meos_root: str | Path) -> dict[str, dict]:
    """Return ``{function: {"inout": {parameter}, "freed": {parameter}, "borrowed":
    {parameter}, "when": {parameter: bool parameter}}}``: the parameters MEOS documents as
    ``@param[in,out]`` and those whose entry carries ``@freed`` or ``@borrowed``, read by the
    @param reader #extract_nullable shares, and the parameter a ``@freed{name}`` names."""
    out: dict[str, dict] = {}
    for f in doxygen_sources(meos_root):
        txt = Path(f).read_text(errors="ignore")
        for m in _FUNC.finditer(txt):
            for pm in _PARAM.finditer(m.group("doc")):
                kinds = []
                if pm.group("dir").replace(" ", "") == "in,out":
                    kinds.append("inout")
                fm = _FREED.search(pm.group("desc"))
                if fm:
                    kinds.append("freed")
                if _BORROWED.search(pm.group("desc")):
                    kinds.append("borrowed")
                for p in (n.strip() for n in pm.group("names").split(",")):
                    for k in kinds:
                        if p:
                            out.setdefault(m.group("name"), {}).setdefault(k, set()).add(p)
                    if p and fm and fm.group("when"):
                        out[m.group("name")].setdefault("when", {})[p] = fm.group("when")
    return out


def extract_borrowed_results(meos_root: str | Path) -> set[str]:
    """Return the functions whose ``@return`` entry ends with ``@borrowed``, read by the
    block reader #extract_param_directions shares."""
    out: set[str] = set()
    for f in doxygen_sources(meos_root):
        txt = Path(f).read_text(errors="ignore")
        for m in _FUNC.finditer(txt):
            for rm in _RETURN.finditer(m.group("doc")):
                if _BORROWED.search(rm.group("desc")):
                    out.add(m.group("name"))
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
        d = directions.get(f["name"], {})
        # A function that may keep its argument releases no type
        freed = d.get("freed", set()) - d.get("when", {}).keys()
        if len(pointers) == 1 and pointers[0]["name"] in freed:
            found.setdefault(_bare(pointers[0]["canonical"]), []).append(f["name"])
    single = {t: fns[0] for t, fns in found.items() if len(fns) == 1}
    several = {t: sorted(fns) for t, fns in found.items() if len(fns) > 1}
    return single, several


def release_alike(fns: list[str]) -> bool:
    """Whether releasers of one type end with the same word, as #family_releaser states."""
    return len({fn.rsplit("_", 1)[-1] for fn in fns}) == 1


def family_releaser(fname: str, fns: list[str]) -> str | None:
    """The function of ``fns``, the releasers of one type as #releasers reports them, that
    belongs to the family of ``fname``. Functions that end with the same word release alike,
    each for the family its name states before that word: #tspatial_stats_make is released by
    #tspatial_stats_free and #geo_stats_make by #geo_stats_free. Functions that end with
    different words do different things (#meos_array_destroy keeps the elements that
    #meos_array_destroy_free frees), and none is chosen."""
    if not release_alike(fns):
        return None
    return next((fn for fn in fns if fname.startswith(fn.rsplit("_", 1)[0] + "_")), None)


def release_facts(idl: dict, meos_root: str | Path, directions: dict) -> dict:
    """What #state_release reads: the releaser of each type and the types with several
    (#releasers), the function freeing any memory MEOS returns, and the layouts, the flat
    images, the structs, the number of parameters and the typedefs #result_release takes."""
    release, several = releasers(idl, directions)
    # The function freeing a void * frees any memory MEOS returns: it releases every value
    # that is one allocation, and it is the releaser of no type of its own
    whole = release.pop("void *", "free")
    return {
        "release": release,
        "several": several,
        "whole": whole,
        "layouts": struct_layouts(meos_root),
        "images": flat_images(idl["functions"]),
        "structs": {st["name"]: st.get("fields") or [] for st in idl.get("structs") or []},
        "arity": {f["name"]: len(f.get("params") or []) for f in idl["functions"]},
        "typedefs": {t["name"]: t["canonical"] for t in idl.get("typedefs") or []},
    }


def state_release(entry: dict, fname: str, value: dict, facts: dict) -> None:
    """State on ``entry`` the ``releasedBy`` and the ``release`` of the caller-owned
    ``value`` of the function ``fname``, a function's own entry for its result as
    #result_release reads it, or a parameter's for the value written through it."""
    t = _bare(value["returnType"]["canonical"])
    by = facts["release"].get(t) or family_releaser(fname, facts["several"].get(t, []))
    if by:
        entry["releasedBy"] = value["releasedBy"] = by
    how = result_release(
        value,
        facts["layouts"],
        facts["structs"],
        facts["arity"],
        facts["typedefs"],
        facts["whole"],
        facts["images"],
    )
    if how:
        entry["release"] = how


def attach_output_ownership(idl: dict, meos_root: str | Path) -> tuple[dict, int]:
    """Record on each output parameter (``shape.outParams``) answering one value through a
    ``T **`` that the caller owns the value (``params[].ownership`` ``"caller"``), and how it
    is released, as #attach_ownership does for a result. Returns ``(idl, count)``."""
    facts = release_facts(idl, meos_root, extract_param_directions(meos_root))
    n = 0
    for f in idl["functions"]:
        shape = f.get("shape") or {}
        arrays = {a["param"] for a in shape.get("outputArrays") or []}
        for p in f.get("params") or []:
            canonical = p["canonical"]
            if p["name"] not in (shape.get("outParams") or []) or p["name"] in arrays:
                continue
            if canonical.count("*") != 2 or "const" in canonical:
                continue
            p["ownership"] = "caller"
            state_release(p, f["name"], {"returnType": {"canonical": canonical.rstrip()[:-1].rstrip()}}, facts)
            n += 1
    return idl, n


def attach_ownership(idl: dict, meos_root: str | Path) -> tuple[dict, dict]:
    """Record, per function, the ownership of its pointer result (``ownership``), the
    function releasing it when MEOS states one (``releasedBy``), what releases a
    caller-owned result whole (``release``), and the ownership of each
    ``@freed`` or ``@param[in,out]`` pointer parameter (``params[].ownership``), with the
    ``bool`` parameter it depends on (``params[].ownershipWhen``). Returns
    ``(idl, counts)``, the types whose releasers do different things under ``several`` and
    the caller-owned result types no rule releases whole under ``unreleased``."""
    directions = extract_param_directions(meos_root)
    borrowed = extract_borrowed_results(meos_root)
    facts = release_facts(idl, meos_root, directions)
    several, whole = facts["several"], facts["whole"]
    counts = {
        "caller": 0,
        "borrowed": 0,
        "releasedBy": 0,
        "freed": 0,
        "replaced": 0,
        "mutated": 0,
        "conditional": 0,
        "borrowedParams": 0,
        "several": {t: fns for t, fns in several.items() if not release_alike(fns)},
        "free": 0,
        "unreleased": {},
    }
    for f in idl["functions"]:
        rt = f["returnType"]
        if _is_pointer(rt["canonical"]):
            if rt["c"].strip().startswith("const") or f["name"] in borrowed:
                f["ownership"] = "borrowed"
                counts["borrowed"] += 1
            else:
                f["ownership"] = "caller"
                counts["caller"] += 1
                t = _bare(rt["canonical"])
                state_release(f, f["name"], f, facts)
                if "releasedBy" in f:
                    counts["releasedBy"] += 1
                if "release" in f:
                    if f["release"] == whole:
                        counts["free"] += 1
                else:
                    counts["unreleased"][t] = counts["unreleased"].get(t, 0) + 1
        d = directions.get(f["name"], {})
        for p in f.get("params") or []:
            if not _is_pointer(p["canonical"]):
                continue
            when = d.get("when", {}).get(p["name"])
            if when:
                flag = next((q for q in f["params"] if q["name"] == when), None)
                if flag is None or flag["canonical"] not in ("bool", "_Bool"):
                    raise ValueError(f"{f['name']}: @freed{{{when}}} of {p['name']} names no bool parameter")
                replaces = p["name"] in d.get("inout", ()) and _is_pointer(rt["canonical"])
                p["ownership"] = "replaced" if replaces else "freed"
                p["ownershipWhen"] = when
                counts["conditional"] += 1
            elif p["name"] in d.get("freed", ()):
                p["ownership"] = "freed"
            elif p["name"] in d.get("inout", ()):
                same = _bare(p["canonical"]) == _bare(rt["canonical"])
                p["ownership"] = "replaced" if same else "mutated"
            elif p["name"] in d.get("borrowed", ()):
                p["ownership"] = "borrowed"
                counts["borrowedParams"] += 1
                continue
            else:
                continue
            counts[p["ownership"]] += 1
    return idl, counts
