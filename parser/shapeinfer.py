"""Infer per-function output-array *shape* from the C signatures.

MEOS array-returning functions follow one fixed convention, so the shape the
codegens need is fully derivable from the headers — no hand-maintained table:

    TYPE  *f(..., int *count)                 -> returns an array of ``count``
    TYPE **f(..., TYPE **extra, int *count)   -> primary array return PLUS one
                                                  or more parallel out-arrays
    f(..., TYPE **values, int count, ...)     -> reads an array of ``count``
    TYPE **f(..., TYPE **values, int count)   -> reads and returns an array of
                                                  ``count``

The output length is always passed *by pointer* (``int *count``); an *input*
array instead carries its length *by value* (``int count``).  That pointer/value
distinction is exactly how a written-back out-array is told apart from a
read-only in-array — e.g. ``temporal_time_split(..., TimestampTz **time_bins,
int *count)`` (out) versus ``tsequence_make(const TInstant **instants, int
count, ...)`` (in).

Alongside ``lengthFrom`` the primary array return also carries its ``element``
type — the return with exactly one pointer level stripped, resolved as a
first-class ``{c, canonical}`` object (mirroring ``returnType``/``params``).  A
binding thus composes its native list/array over ``element.canonical`` through
its EXISTING per-type marshaller, never re-parsing the return string — the
zero-heuristic collection boundary (see binding-is-thin-io-shell-over-meos).

This replaces the ``meta/meos-meta.json`` shape entries, which had drifted to a
3-function stub and silently mis-classified every out-array as an input
parameter, breaking the split / space-split / mvtgeom / normalize families in
every binding generated from the IDL.
"""

from __future__ import annotations

import re

# Parameters that accept NULL by MEOS convention regardless of the function.
# ``srs`` is the optional spatial-reference string of every ``*_as_*json`` /
# text output function — passing NULL means "no CRS".  Nullability is otherwise
# semantic (not signature-derivable), so this stays a narrow, named convention
# rather than a blanket rule; extend only when a binding's tests prove a param
# is passed None.
_NULLABLE_BY_CONVENTION = {"srs"}


def _out_count_param(func: dict) -> str | None:
    """Return the name of the by-pointer output count param, if the function
    has one.  This is the marker that the function returns array(s)."""
    for p in func.get("params", []):
        if p["name"] == "count" and p.get("cType", "").strip() == "int *":
            return p["name"]
    return None


def _is_written_back_array(p: dict) -> bool:
    """A non-const pointer parameter the callee ALLOCATES and writes back, i.e.
    a parallel output array.

    The callee writes ``*p = <the array>``, and an array of ``E`` is spelled
    ``E *``, so such a parameter is spelled ``E **`` — one pointer level for the
    array and one for the write-back.  Stripping both leaves ``E``, and ``E`` is
    what says whether the callee can have allocated the array at all: a binding
    reads an array of by-value scalars (``TimestampTz **bins`` -> ``TimestampTz``)
    or an array of pointers (``SpanSet ***result`` -> ``SpanSet *``), and nothing
    else.  A MEOS value type left bare — ``Jsonb **values`` -> ``Jsonb`` — is
    neither: MEOS holds such a value by reference, never by value in an array,
    so that parameter is an array the CALLER allocates and the callee only
    fills.  Reading it as callee-allocated makes every binding hand the callee
    one element's worth of storage and take the first element it writes for the
    address of the array."""
    ct = p.get("cType", "")
    if "**" not in ct or ct.lstrip().startswith("const"):
        return False
    element = _strip_one_ptr(_strip_one_ptr(ct))
    return element.endswith("*") or _bare(element) in _ELEMENT_SCALARS


def _strip_one_ptr(ctype: str) -> str:
    """Remove exactly one trailing ``*`` (with any surrounding space) — the
    inverse of "an array of ``E`` is spelled ``E *``".  ``double *`` -> ``double``
    (a by-value element); ``struct TInstant **`` -> ``struct TInstant *`` (an
    array of element pointers).  Mechanical and canonical, NOT a heuristic."""
    s = ctype.rstrip()
    if s.endswith("*"):
        s = s[:-1].rstrip()
    return s


#: The C scalars an array of by-value elements is made of.  A pointer to one of
#: these beside a length is an array; a pointer to a MEOS value type beside an
#: integer is a value and a number, as ``text_left(text *txt, int n)`` is.
#: ``char *`` is a string in every binding and never an array of characters.
_ELEMENT_SCALARS = frozenset(
    {
        "bool",
        "int8",
        "int8_t",
        "uint8",
        "uint8_t",
        "short",
        "int16",
        "int16_t",
        "uint16",
        "uint16_t",
        "int",
        "int32",
        "int32_t",
        "uint32",
        "uint32_t",
        "float",
        "Oid",
        "DateADT",
        "long",
        "int64",
        "int64_t",
        "uint64",
        "uint64_t",
        "double",
        "float8",
        "Datum",
        "Timestamp",
        "TimestampTz",
        "TimeADT",
        "TimeOffset",
        "size_t",
    }
)

#: The by-value integer spellings a length is written in.
_LENGTH_TYPES = frozenset(
    {
        "int",
        "int32",
        "int32_t",
        "uint32",
        "uint32_t",
        "int64",
        "int64_t",
        "uint64",
        "uint64_t",
        "size_t",
        "int16",
    }
)


def _bare(ctype: str) -> str:
    return " ".join((ctype or "").replace("const ", "").split())


def _is_array_param(prm: dict) -> bool:
    """Whether a parameter is an array by its type alone, as #_input_arrays reads a run: a
    pointer to pointers other than a string array or an untyped one, or a pointer to a
    scalar element."""
    ctype = _bare(prm.get("cType"))
    if ctype.endswith("**"):
        return ctype not in ("char **", "void **")
    return ctype.endswith("*") and ctype[:-1].strip() in _ELEMENT_SCALARS


def _input_arrays(func: dict) -> list:
    """The array ARGUMENTS a function reads, with the parameter each takes its
    length from.

    An input array is a parameter that is an array of pointers (``TYPE **``) or
    of by-value scalars (``uint8_t *``, ``int64_t *``), followed by a by-value
    integer.  That the length is by VALUE is what tells an argument apart from
    a written-back out-array, whose length is by POINTER — the same distinction
    this module already reads in the other direction.

    Without it a binding matches the LENGTH PARAMETER'S NAME, and the names
    disagree: ``count``, ``size``, ``ngeoms``, ``keys_len``, ``path_len``,
    ``pixels_size``, ``wkb_size``, ``count1``.  Every one of them is a length,
    and a binding that knows only some of them silently drops the rest.

    A RUN of arrays shares the one length that follows it.  Arrays read in
    parallel are declared together and counted once — ``jsonb_make_two_arg(text
    **keys, text **values, int count)`` pairs the two element by element, and
    ``tpointseq_make_coords`` reads four — so the length belongs to every array
    of the run, not only to the one the count happens to sit beside.  Where a
    family counts each array separately the run is one long and this says what
    it always said: ``edwithin_tgeoarr_tgeoarr(arr1, count1, arr2, count2, …)``
    keeps ``arr1`` on ``count1``.
    """
    params = func.get("params", [])
    is_array = _is_array_param
    out = []
    start = 0
    while start < len(params):
        if not is_array(params[start]):
            start += 1
            continue
        end = start
        while end < len(params) and is_array(params[end]):
            end += 1
        if end < len(params) and _bare(params[end].get("cType")) in _LENGTH_TYPES:
            for prm in params[start:end]:
                out.append(
                    {
                        "param": prm["name"],
                        "lengthFrom": {"kind": "param", "name": params[end]["name"]},
                        # The element reads as the return's does — the type with one
                        # pointer level off and no `const`, which belongs to the
                        # argument rather than to the element type a binding marshals.
                        "element": {
                            "c": _strip_one_ptr(_bare(prm.get("cType"))),
                            "canonical": _strip_one_ptr(_bare(prm.get("canonical") or prm.get("cType"))),
                        },
                    }
                )
        start = end
    return out


_ARRAY_DOC = re.compile(r"(an\s+)?array\b", re.I)
_COUNT_DOC = re.compile(r"number of elements\b", re.I)


def attach_struct_input_arrays(idl: dict, docs: dict) -> tuple[dict, int]:
    """(idl, number of arrays added) once ``shape.inputArrays`` also names each contiguous
    array of structs a function reads.

    A pointer to one struct and a pointer to the first of several are the same C type:
    ``spanset_make(Span *spans, int count)`` reads ``count`` spans, ``stbox_round(const
    STBox *box, int maxdd)`` one box. The MEOS documentation tells them apart, which is
    why this runs once the ``@param`` text is read (#extract_param_docs of
    parser/nullable.py): a single-pointer parameter documented as an array (``Array of
    spans``) followed by a by-value integer documented as its number of elements
    (``Number of elements in the array``) is an input array with that length, as
    #_input_arrays states an array of pointers or of scalars. An integer documented
    otherwise (``Index`` in ``meos_array_get``) is not a length."""
    n = 0
    for func in idl["functions"]:
        params = func.get("params", [])
        fdocs = docs.get(func["name"]) or {}
        shape = func.get("shape") or {}
        known = {a["param"] for a in shape.get("inputArrays") or ()}
        found = []

        def array(prm, count):
            return {
                "param": prm["name"],
                "lengthFrom": {"kind": "param", "name": count},
                "element": {
                    "c": _strip_one_ptr(_bare(prm.get("cType"))),
                    "canonical": _strip_one_ptr(_bare(prm.get("canonical") or prm.get("cType"))),
                },
            }

        # The length each array already stated takes, so a run walks past one counted
        # by the same integer: rtree_load_span(rtree, boxes, ids, count) reads count
        # boxes and count ids, and #_input_arrays has stated ids.
        counted = {a["param"]: (a.get("lengthFrom") or {}).get("name") for a in shape.get("inputArrays") or ()}
        for i, nxt in enumerate(params[1:]):
            if _bare(nxt.get("cType")) not in _LENGTH_TYPES or not _COUNT_DOC.match(fdocs.get(nxt["name"], "")):
                continue
            # The array of structs nearest the count, then the arrays documented as
            # such before it, are of the same run, which #_input_arrays ends at the
            # array of structs: raster_value_series(traj, rasts, spans, count) reads
            # count rasters and count spans.
            run, struct_seen = [], False
            for before in reversed(params[: i + 1]):
                if before["name"] in known:
                    if counted.get(before["name"]) == nxt["name"]:
                        continue
                    break
                ctype = _bare(before.get("cType"))
                if not _ARRAY_DOC.match(fdocs.get(before["name"], "")):
                    break
                if not struct_seen and ctype.endswith("*") and not ctype.endswith("**"):
                    struct_seen = True
                elif not (struct_seen and _is_array_param(before)):
                    break
                run.insert(0, array(before, nxt["name"]))
            if struct_seen:
                found.extend(run)
        if found:
            func.setdefault("shape", {}).setdefault("inputArrays", []).extend(found)
            n += len(found)
    return idl, n


def attach_counted_array_returns(idl: dict) -> tuple[dict, int]:
    """(idl, number of returns stated) once ``shape.arrayReturn`` also states each array
    a function returns as long as an array it reads.

    ``temparr_round(Temporal **temp, int count, int maxdd)`` answers one rounded value
    per value it reads, so its ``Temporal **`` holds ``count`` elements, and no ``int
    *count`` out-parameter says so, as #infer_shapes requires. The types say it: the
    return is the element of a stated input array with one more pointer level, which is
    how an array of that element is spelled. ``stboxarr_round(const STBox *boxarr, int
    count, int maxdd)`` reads ``count`` boxes and returns ``count`` boxes as ``STBox *``.
    A return of the element type itself is one element, not an array:
    ``temporal_merge_array(Temporal **temparr, int count)`` returns one ``Temporal *``.

    An array of strings is the text of an array it reads, one string per element:
    ``tspatialarr_as_text(const Temporal **temparr, int count, int maxdd)`` returns
    ``count`` strings as ``char **``. A ``char **`` return beside exactly one input
    array takes that array's length, whatever its element; beside two it names none.

    The array return takes its length from that input array's ``lengthFrom`` and reads
    its ``element`` from the return, as #infer_shapes states both. It runs after
    #attach_struct_input_arrays, which states the arrays of structs it compares with."""
    n = 0
    for func in idl["functions"]:
        shape = func.get("shape") or {}
        if "arrayReturn" in shape or _out_count_param(func):
            continue
        rtype = func.get("returnType", {})
        ret = rtype.get("c", "")
        if not ret.rstrip().endswith("*"):
            continue
        elem = _bare(_strip_one_ptr(ret))
        inputs = shape.get("inputArrays") or ()
        lengths = {a["lengthFrom"]["name"]: a["lengthFrom"] for a in inputs if _bare(a["element"]["c"]) == elem}
        if not lengths and elem == "char *" and len(inputs) == 1:
            lengths = {inputs[0]["lengthFrom"]["name"]: inputs[0]["lengthFrom"]}
        if len(lengths) != 1:
            continue
        shape["arrayReturn"] = {
            "lengthFrom": dict(next(iter(lengths.values()))),
            "element": {
                "c": _strip_one_ptr(ret),
                "canonical": _strip_one_ptr(rtype.get("canonical", ret)),
            },
        }
        n += 1
    return idl, n


def _is_index_pair_return(func: dict, count: str) -> bool:
    """Whether the ``int *`` return is a FLATTENED array of index PAIRS.

    The NxN kernels (``*_tgeoarr_tgeoarr``) take one or more ``(TYPE **arr, int n)``
    array arguments and answer which elements of one array relate to which of the
    other.  Their ``@param[out] count`` is the number of resulting index PAIRS while
    the returned ``int *`` holds ``2 * count`` ints, ``[i0, j0, i1, j1, ...]`` — so a
    consumer that reads ``count`` ints reads half the answer.  Nothing in
    ``lengthFrom`` says that, which is why every binding either re-derived the factor
    or marshalled these by hand.

    The convention is structural, so it is derived rather than listed: an ``int *``
    return, an ``int *count`` out-parameter, and at least one ``(TYPE **, int)``
    argument pair — the shape that makes an index into each input array meaningful.
    """
    params = func.get("params", [])
    arrays = 0
    for i, prm in enumerate(params):
        c = (prm.get("cType") or "").replace(" ", "")
        if c.endswith("**") and i + 1 < len(params):
            nxt = (params[i + 1].get("cType") or "").replace(" ", "")
            if nxt == "int":
                arrays += 1
    if arrays < 1:
        return False
    return any((prm.get("cType") or "").replace(" ", "") == "int*" and prm.get("name") == count for prm in params)


def _variable_length_types(idl: dict) -> frozenset:
    """The types whose values have no fixed length: each one a function named
    ``_mem_size`` sizes from a pointer to one value, as #_image of
    parser/codecs.py reads the size of a value's image (``geo_mem_size`` sizes a
    ``GSERIALIZED``, ``temporal_mem_size`` a ``Temporal``). A ``Span`` or an
    ``STBox`` has the length clang lays it in and no such function."""
    out = set()
    for f in idl.get("functions", []):
        params = f.get("params") or []
        if not f["name"].endswith("_mem_size") or len(params) != 1:
            continue
        ctype = _bare(params[0].get("cType")).replace("struct ", "")
        if ctype.endswith("*") and not ctype.endswith("**"):
            out.add(_strip_one_ptr(ctype))
    return frozenset(out)


def _shape_from_count(func: dict, count: str, varlen: frozenset = frozenset()) -> tuple[int, int]:
    """State the arrays an output count is the length of, and answer how many
    array returns and output arrays were stated.

    The primary pointer return takes its length from the count. Each parallel
    written-back out-array (``TYPE **extra`` beside the count) is one array; with
    no pointer return to take a length from, each states its own, the count,
    so a binding reads the out-arrays of ``tpoint_as_mvtgeom`` as it reads those
    beside an array return. A pointer to a value of a type in ``varlen``
    (#_variable_length_types) is that one value and not an array, since values
    of no fixed length cannot lie one after another in a C array: an array of
    them is spelled ``TYPE **``. ``tpoint_as_mvtgeom`` answers one
    ``GSERIALIZED *`` and ``*count`` times through ``timesarr``."""
    n_arr = 0
    shape = func.setdefault("shape", {})
    rtype = func.get("returnType", {})
    ret = rtype.get("c", "")
    returns_array = ret.rstrip().endswith("*") and _strip_one_ptr(_bare(ret).replace("struct ", "")) not in varlen
    if returns_array:
        ar = shape.setdefault("arrayReturn", {})
        ar["lengthFrom"] = {"kind": "param", "name": count}
        # Element type = the return with exactly one pointer level stripped,
        # resolved canonically so every binding reads a first-class
        # ``{c, canonical}`` type object (mirroring ``returnType``/``params``)
        # and routes it through its EXISTING per-type marshaller — never
        # re-parsing the return string.  ``double *`` -> ``double`` (by-value);
        # ``struct TInstant **`` -> ``struct TInstant *`` (array of pointers).
        ar["element"] = {
            "c": _strip_one_ptr(ret),
            "canonical": _strip_one_ptr(rtype.get("canonical", ret)),
        }
        # How many elements make up ONE unit of `lengthFrom`.  Omitted when it is
        # 1 (the ordinary case); 2 for the NxN kernels, whose count is a number
        # of index PAIRS over a flattened `[i0, j0, i1, j1, ...]` return.  A
        # binding multiplies `lengthFrom` by it and never re-derives the factor.
        if _strip_one_ptr(ret).strip() == "int" and _is_index_pair_return(func, count):
            ar["groupSize"] = 2
        n_arr += 1
    out = [{"param": p["name"]} for p in func["params"] if p["name"] != count and _is_written_back_array(p)]
    if not returns_array:
        for entry in out:
            entry["lengthFrom"] = {"kind": "param", "name": count}
    if out:
        shape["outputArrays"] = out
    return n_arr, len(out)


_OUTPUT_COUNT_DOC = re.compile(r"number of \w+ in the output array\b", re.I)


def attach_documented_output_counts(idl: dict, docs: dict) -> tuple[dict, int]:
    """(idl, number of counts read) once each output count the MEOS documentation
    names states the arrays it is the length of, as #infer_shapes states those of
    the out-parameter named ``count``.

    MEOS names its output counts ``count`` almost everywhere, and #_out_count_param
    reads that name, but the documentation is what says it: every one is an
    ``int *`` documented ``Number of <elements> in the output array``.
    ``jsonbset_exists_array(..., int *rescount)`` answers ``rescount`` booleans and
    documents ``rescount`` as ``Number of values in the output array``. It runs once
    the ``@param`` text is read (#extract_param_docs of parser/nullable.py), as
    #attach_struct_input_arrays does, and leaves a function #infer_shapes already
    shaped from its ``count`` as it is."""
    n = 0
    varlen = _variable_length_types(idl)
    for func in idl["functions"]:
        if _out_count_param(func):
            continue
        fdocs = docs.get(func["name"]) or {}
        counts = [
            p["name"]
            for p in func.get("params", [])
            if _bare(p.get("cType")) == "int *" and _OUTPUT_COUNT_DOC.match(fdocs.get(p["name"], ""))
        ]
        if len(counts) != 1:
            continue
        arr, oa = _shape_from_count(func, counts[0], varlen)
        if arr or oa:
            n += 1
    return idl, n


_ANSWERED_BY_DOC = re.compile(r"array answered by #(?P<fn>\w+)\(\)", re.I)


def attach_array_releases(idl: dict, docs: dict) -> tuple[dict, int]:
    """(idl, number of releases stated) once each array return states the function
    that releases it, as ``shape.arrayReturn.releasedBy``.

    ``raster_dump_as_polygons`` answers an array of ``GeomVal``, each holding a
    geometry, and the array is released, geometries with it, by
    ``geomval_arr_free(GeomVal *gvarr, int count)``. The MEOS documentation is what
    says so: the releasing function documents its array as the ``Array answered by
    #raster_dump_as_polygons()``. That parameter is one of its input arrays
    (#attach_struct_input_arrays), and its element is the element of the array the
    named function returns, so the link holds in the types as well as in the words.
    It runs once the input arrays of structs and the array returns are stated."""
    by_name = {f["name"]: f for f in idl["functions"]}
    n = 0
    for func in idl["functions"]:
        fdocs = docs.get(func["name"]) or {}
        for arr in (func.get("shape") or {}).get("inputArrays") or ():
            m = _ANSWERED_BY_DOC.match(fdocs.get(arr["param"], ""))
            if not m:
                continue
            producer = by_name.get(m.group("fn"))
            ret = ((producer or {}).get("shape") or {}).get("arrayReturn")
            if not ret or _bare(ret["element"]["c"]) != _bare(arr["element"]["c"]):
                continue
            ret["releasedBy"] = {"function": func["name"], "param": arr["param"]}
            n += 1
    return idl, n


def infer_shapes(idl: dict) -> tuple[dict, dict]:
    """Populate ``func['shape']`` with ``arrayReturn``/``outputArrays`` derived
    from the signatures.  Returns ``(idl, stats)``.  Idempotent and additive:
    only the array-output families are touched, everything else is untouched."""
    n_arr = n_oa = n_ia = 0
    varlen = _variable_length_types(idl)
    for func in idl["functions"]:
        inputs = _input_arrays(func)
        if inputs:
            func.setdefault("shape", {})["inputArrays"] = inputs
            n_ia += len(inputs)
        count = _out_count_param(func)
        if not count:
            continue  # not array-returning; nothing more to infer
        arr, oa = _shape_from_count(func, count, varlen)
        n_arr += arr
        n_oa += oa
    return idl, {"arrayReturn": n_arr, "outputArrays": n_oa, "inputArrays": n_ia}
