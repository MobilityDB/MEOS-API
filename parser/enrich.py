"""Service-projection enrichment.

Derives, for every function and type in the parsed catalog, the metadata a
service generator (OpenAPI, MCP, gRPC, ...) needs but that *cannot* be read
from C headers:

- ``category``     — a coarse semantic class (constructor, predicate, io, ...).
- ``typeEncodings``— for each opaque C type, how it round-trips to the wire
                      (text, EWKT, WKB, EWKB, hex WKB, hex EWKB, MF-JSON) and the functions,
                      and under ``bytes`` the reader and writer of its WKB bytes.
- ``network``      — whether the function can be projected onto a *stateless*
                      endpoint, and if not, why.
- ``wire``         — per-parameter and return value, the concrete request /
                      response representation a generator should emit.

Everything here is a heuristic *default*. The pass runs before the manual
merge step, so any field can be overridden per function/type from
``meta/meos-meta.json`` (the merger applies on top). This module is
deliberately free of any libclang dependency: it operates purely on the
parsed ``idl`` dict and is therefore unit-testable on its own.

Note: libclang emits *canonical* C spellings — ``struct Temporal *`` (not
``Temporal *``), ``unsigned char`` (not ``uint8_t``), ``long`` (not
``int64_t``), and MEOS uses ``int`` for booleans. The heuristics below match
those canonical spellings. See ``docs/enrichment.md`` for the full contract.
"""

import re

# Ordered category vocabulary. The first matching rule wins.
CATEGORIES = (
    "lifecycle",  # library/process setup, configuration, teardown
    "index",  # in-memory index objects (RTree, ...)
    "io",  # parse/serialize between a value and a wire encoding
    "aggregate",  # aggregate transition/combine/final functions
    "predicate",  # boolean question about value(s)
    "constructor",  # build a value (_make, _copy)
    "setop",  # set algebra (union/intersection/minus/...)
    "conversion",  # convert one value into another representation
    "accessor",  # read a component/property of a value
    "transformation",  # value -> value of the same family
    "other",  # anything not classified above
)

# Canonical integer spellings: C's own names, and the fixed-width and size types the C
# standard names, which #normalize_canonical of parser/typerecover.py states a MEOS or
# PostgreSQL integer typedef by (`int32` is `int32_t`, `H3Index` is `uint64_t`).
_INT_BASES = {
    "char",
    "signed char",
    "unsigned char",
    "short",
    "unsigned short",
    "int",
    "unsigned int",
    "long",
    "unsigned long",
    "long long",
    "unsigned long long",
    "int8_t",
    "int16_t",
    "int32_t",
    "int64_t",
    "uint8_t",
    "uint16_t",
    "uint32_t",
    "uint64_t",
    "intptr_t",
    "uintptr_t",
    "size_t",
    "ptrdiff_t",
}
_FLOAT_BASES = {"float", "double", "long double"}
_BOOL_BASES = {"bool", "_Bool"}
# char-like pointers carry text or bytes (WKB) — represented as a JSON string.
_STRING_PTR_BASES = {"char", "signed char", "unsigned char"}

# name suffix -> encoding produced (encoder) / consumed (decoder). Each format is an
# encoding of its own: the text (``*_out``, ``*_as_text``) beside the extended text carrying
# the SRID (``*_as_ewkt``), the WKB bytes (``*_as_wkb``) beside the extended ones
# (``*_as_ewkb``), and the hex string of each (``*_as_hexwkb``, ``*_as_hexewkb``), as the
# SQL functions asText, asEWKT, asBinary, asEWKB, asHexWKB, asHexEWKB and asMFJSON name
# them (#_SQL_ENCODERS).
_ENCODERS = [
    (re.compile(r"_out$"), "text"),
    (re.compile(r"_as_text$"), "text"),
    (re.compile(r"_as_wkt$"), "text"),
    (re.compile(r"_as_ewkt$"), "ewkt"),
    (re.compile(r"_as_mfjson$"), "mfjson"),
    (re.compile(r"_as_geojson$"), "mfjson"),
    (re.compile(r"_as_hex_?wkb$"), "hexwkb"),
    (re.compile(r"_as_hex_?ewkb$"), "hexewkb"),
    (re.compile(r"_as_wkb$"), "wkb"),
    (re.compile(r"_as_ewkb$"), "ewkb"),
]
_DECODERS = [
    (re.compile(r"_in$"), "text"),
    (re.compile(r"_from_wkt$"), "text"),
    (re.compile(r"_from_text$"), "text"),
    (re.compile(r"_from_ewkt$"), "ewkt"),
    (re.compile(r"_from_mfjson$"), "mfjson"),
    (re.compile(r"_from_geojson$"), "mfjson"),
    (re.compile(r"_from_hex_?wkb$"), "hexwkb"),
    (re.compile(r"_from_hex_?ewkb$"), "hexewkb"),
    (re.compile(r"_from_wkb$"), "wkb"),
    (re.compile(r"_from_ewkb$"), "ewkb"),
]
# SQL name -> encoding: the portable writer each format has (``asText``) and the
# portable reader of each type (``cbufferFromEWKT``). A function a signature names so
# serves that encoding for the signature's SQL type, whatever its C name
# (``cbuffer_in`` backs both ``cbufferFromText`` and ``cbufferFromEWKT``).
_SQL_ENCODERS = {
    "asText": "text",
    "asEWKT": "ewkt",
    "asBinary": "wkb",
    "asEWKB": "ewkb",
    "asHexWKB": "hexwkb",
    "asHexEWKB": "hexewkb",
    "asMFJSON": "mfjson",
}
_SQL_DECODERS = [
    (re.compile(r"[a-z0-9]FromText$"), "text"),
    (re.compile(r"[a-z0-9]FromEWKT$"), "ewkt"),
    (re.compile(r"[a-z0-9]FromBinary$"), "wkb"),
    (re.compile(r"[a-z0-9]FromEWKB$"), "ewkb"),
    (re.compile(r"[a-z0-9]FromHexWKB$"), "hexwkb"),
    (re.compile(r"[a-z0-9]FromHexEWKB$"), "hexewkb"),
    (re.compile(r"[a-z0-9]FromMFJSON$"), "mfjson"),
]
# The encodings a value travels in as a string, in the order a class's ``in`` and ``out``
# take the first it both reads and writes: the extended text before the text, so a
# spatial value keeps its SRID; the WKB bytes and the extended WKB bytes are no string.
_STRING_ENCODINGS = ("ewkt", "text", "mfjson", "hexwkb", "hexewkb")
_BYTE_ENCODINGS = ("wkb", "ewkb")
_IO_RE = [rx for rx, _ in _DECODERS + _ENCODERS]

_LIFECYCLE_RE = re.compile(r"^meos_")
_INDEX_RE = re.compile(r"^rtree_")
_AGG_RE = re.compile(r"(_transfn|_combinefn|_finalfn)$|_tagg|_collect$")
_CONSTRUCTOR_RE = re.compile(r"(_make|_copy)$")
_SETOP_RE = re.compile(r"^(union|intersection|minus|difference)_")
_CONVERSION_RE = re.compile(r"_to_|_from_base|_from_|_as_")
_ACCESSOR_RE = re.compile(
    r"(_values?|_start_value|_end_value|_min_value|_max_value|_srid|_timespan|"
    r"_duration|_length|_num_[a-z]+|_n|_lower|_upper|_start_[a-z]+|_end_[a-z]+|"
    r"_get_[a-z]+|_value_n)$"
)
# MEOS predicates return `int`, so they must be recognised by name.
_PREDICATE_RE = re.compile(
    r"^(ever|always)_|(_eq|_ne|_lt|_le|_gt|_ge|_cmp)$|"
    r"^(contains|contained|overlaps|overbefore|overafter|overleft|overright|"
    r"overbelow|overabove|overfront|overback|left|right|below|above|front|"
    r"back|before|after|adjacent|same|intersects|disjoint|touches|dwithin|"
    r"covers|coveredby|equals|crosses|within|relate)_|"
    r"^t(eq|ne|lt|le|gt|ge|contains|intersects|disjoint|touches|dwithin)_"
)

_QUAL_RE = re.compile(r"\b(const|volatile|struct|union|enum)\b")


def _base(c_type: str) -> str:
    """Bare type token: qualifiers, ``struct``/``union``/``enum`` and ``*``
    stripped (so ``const struct Temporal *`` -> ``Temporal``)."""
    return " ".join(_QUAL_RE.sub(" ", c_type).replace("*", " ").split())


def _ptr_depth(c_type: str) -> int:
    return c_type.count("*")


def _scalar_wire(c_type: str, enums: set):
    """Wire descriptor for a non-opaque scalar/string/enum, else ``None``."""
    base, depth = _base(c_type), _ptr_depth(c_type)
    if base == "void" and depth == 0:
        return {"kind": "void"}
    # char-likes and PostgreSQL `text` are just strings on the wire.
    if depth == 1 and (base in _STRING_PTR_BASES or base == "text"):
        return {"kind": "json", "json": "string"}
    if depth == 0:
        if base in _BOOL_BASES:
            return {"kind": "json", "json": "boolean"}
        if base in _FLOAT_BASES:
            return {"kind": "json", "json": "number"}
        if base in _INT_BASES:
            return {"kind": "json", "json": "integer"}
        if base in enums:
            return {"kind": "json", "json": "string", "enum": base}
    return None


def _is_scalar_pointer(c_type: str, enums: set) -> bool:
    """``int *`` / ``double *`` / ``interpType *`` etc. — an array/out-param,
    as opposed to a pointer to an opaque value (``struct Temporal *``)."""
    base, depth = _base(c_type), _ptr_depth(c_type)
    if depth >= 2:
        return True
    if depth == 1 and base not in _STRING_PTR_BASES:
        return base in _INT_BASES or base in _FLOAT_BASES or base in _BOOL_BASES or base in enums
    return False


# No literal of the parameter's kind: #_call_default answers this rather than None, a value.
_UNSTATED = object()


def _call_default(literal, kind: str):
    """The value of ``literal``, the ``_callLiteral`` #attach_call_literals of
    parser/boundargs.py sets, as a ``kind`` (``integer``, ``number``, ``boolean`` or
    ``string``) default: ``-1`` reads -1, ``NULL`` None for a string; a macro name or a
    literal of another kind is #_UNSTATED."""
    if literal is None:
        return _UNSTATED
    if kind == "integer" and re.fullmatch(r"-?\d+", literal):
        return int(literal)
    if kind == "number" and re.fullmatch(r"-?\d+(?:\.\d+)?", literal):
        return float(literal)
    if kind == "boolean" and literal in ("true", "false"):
        return literal == "true"
    if kind == "string" and literal == "NULL":
        return None
    return _UNSTATED


def _aux_specs(params: list):
    """Defaults for the trailing args of an in/out helper.

    Real MEOS in/out helpers are not pure ``(str)->T`` / ``(T)->str``: they
    take trailing *formatting* scalars — ``temporal_out(temp, int maxdd)``,
    ``*_as_mfjson(temp, with_bbox, flags, precision, srs)``. Those are safe
    to default, so the helper still satisfies the stateless contract.

    Returns the aux spec list (one ``{name, kind, default}`` per trailing
    param), or ``None`` if any trailing parameter is *not* a defaultable
    formatting scalar — a semantic ``*type`` tag (``temporal_in``'s
    ``temptype``), a pointer/array (``*_as_wkb``'s ``size_out``), etc. —
    which disqualifies the helper entirely.
    """
    specs = []
    for p in params:
        sc = _scalar_wire(p["canonical"], set())
        if sc is None or sc.get("kind") != "json":
            return None  # pointer / array / opaque aux
        nm = p["name"].lower()
        if "type" in nm:  # temptype/basetype/settype tag
            return None
        j = sc["json"]
        passed = _call_default(p.get("_callLiteral"), j)
        if passed is not _UNSTATED:
            default = passed
        elif j == "integer":
            default = 15 if any(k in nm for k in ("maxdd", "decimal", "digit", "precision")) else 0
        elif j == "number":
            default = 0.0
        elif j == "boolean":
            default = False
        else:  # string (e.g. srs) -> NULL
            default = None
        specs.append({"name": p["name"], "kind": j, "default": default})
    return specs


def _wire_encodings(te: dict) -> list:
    """The encodings of the class ``te`` a value crosses a service in: those of
    #_STRING_ENCODINGS, as the WKB bytes of ``wkb`` and ``ewkb`` are no JSON string."""
    return [e for e in te["encodings"] if e in _STRING_ENCODINGS]


def wire_pair(decoders: dict, encoders: dict) -> tuple:
    """(encoding of ``in``, encoding of ``out``): the first of #_STRING_ENCODINGS the
    class both reads and writes through one function each, so a service reads a value in
    the format it writes it in; else the first it reads and the first it writes."""
    both = next((e for e in _STRING_ENCODINGS if e in decoders and e in encoders), None)
    if both:
        return both, both
    return (
        next((e for e in _STRING_ENCODINGS if e in decoders), None),
        next((e for e in _STRING_ENCODINGS if e in encoders), None),
    )


def build_type_encodings(functions: list, structs: set, values: frozenset = frozenset()) -> dict:
    """Scan the catalog for the in/out functions of every opaque struct.

    A *decoder* turns a wire string into an object (returns ``struct T *``,
    first arg a char-like string). An *encoder* turns an object into a wire
    string (returns ``char *``, first arg ``const struct T *``). Trailing
    *formatting* scalars are allowed and defaulted (see ``_aux_specs``); a
    non-defaultable trailing arg disqualifies the helper, an out-parameter the
    function's ``shape.outParams`` lists, as the ``size_t *size_out`` of a string
    writer, being no input. Only declared structs qualify, so primitives never
    register by accident.

    A name in ``values`` is a type passed by value, as PostgreSQL passes its
    ``TimestampTz`` and ``DateADT``: its decoder returns it and its encoder takes it
    without a pointer (``TimestampTz timestamptz_in(const char *, int32_t)``,
    ``char *timestamptz_out(TimestampTz, size_t *)``).
    """
    enc: dict[str, dict] = {}

    def slot(b: str) -> dict:
        return enc.setdefault(b, {"encodings": set(), "encoders": {}, "decoders": {}})

    for fn in functions:
        name = fn["name"]
        ret = fn["returnType"]["canonical"]
        params = fn.get("params", [])
        if not params:
            continue
        p0 = params[0]["canonical"]
        rb, rd = _base(ret), _ptr_depth(ret)
        pb, pd = _base(p0), _ptr_depth(p0)
        # None => non-defaultable trailing arg; the out-parameters, a string
        # writer's size_out among them, are set aside as #_trailing of
        # parser/codecs.py sets them aside
        out = set((fn.get("shape") or {}).get("outParams") or ())
        aux = _aux_specs([p for p in params[1:] if p["name"] not in out])

        # Decoder: const char* (+ defaultable scalar aux) -> opaque struct
        if aux is not None and (rd >= 1 or rb in values) and rb in structs and pd == 1 and pb in _STRING_PTR_BASES:
            for rx, encoding in _DECODERS:
                if rx.search(name) and encoding not in _BYTE_ENCODINGS:
                    s = slot(rb)
                    s["encodings"].add(encoding)
                    s["decoders"].setdefault(encoding, {})[name] = aux
                    break

        # Encoder: const struct T* (+ defaultable scalar aux) -> char*
        if aux is not None and rd == 1 and rb in _STRING_PTR_BASES and (pd >= 1 or pb in values) and pb in structs:
            for rx, encoding in _ENCODERS:
                if rx.search(name) and encoding not in _BYTE_ENCODINGS:
                    s = slot(pb)
                    s["encodings"].add(encoding)
                    s["encoders"].setdefault(encoding, {})[name] = aux
                    break

    # Several typed functions can serve one encoding (e.g. tbool_in,
    # tint_in, ... all decode a `Temporal *`). Prefer the *generic root*
    # (`<type>_in` / `_out`) so the chosen in/out works for every subtype
    # (and `temporal_out` correctly serialises any subtype); fall back to a
    # deterministic alphabetical pick otherwise.
    dec_suffix = {
        "text": "_in",
        "ewkt": "_in",
        "mfjson": "_from_mfjson",
        "hexwkb": "_from_hexwkb",
        "hexewkb": "_from_hexewkb",
    }
    enc_suffix = {"ewkt": "_as_ewkt", "mfjson": "_as_mfjson", "hexwkb": "_as_hexwkb", "hexewkb": "_as_hexewkb"}

    # PostgreSQL's own spelling `pg_X` yields to the name MEOS states it under,
    # `X`, when both serve a type: `timetz_in` calls `pg_timetz_in`, and only the
    # first is the MEOS function a binding calls.
    # Of several candidates the one named for the class wins, then, where ``prefer``
    # says so, one ending in ``suffix`` (``geo_as_text`` before ``geo_out``): the pick
    # #keyed of parser/codecs.py makes from the SQL signatures, for a class having none.
    def choose(cands: dict, base: str, suffix: str, prefer: bool = False) -> str:
        pool = [c for c in cands if not (c.startswith("pg_") and c[3:] in cands)]
        generic = base.lower() + suffix
        if generic in pool:
            return generic
        return sorted([c for c in pool if prefer and c.endswith(suffix)] or pool)[0]

    # The byte codec of a type, beside its wire encodings: a reader
    # ``T *f(const uint8_t *wkb, size_t size)`` and a writer
    # ``uint8_t *f(const T *, uint8_t variant, size_t *size_out)``, recognised by
    # shape. The bytes are no wire string, so they add no ``encodings`` entry; an
    # in-process binding carries a value as them (the JVM engines).
    bread: dict[str, list] = {}
    bwrite: dict[str, list] = {}
    for fn in functions:
        params = fn.get("params", [])
        ret = fn["returnType"]["canonical"]
        cs = [p["canonical"] for p in params]
        if (
            len(cs) == 2
            and _base(cs[0]) == "uint8_t"
            and _ptr_depth(cs[0]) == 1
            and _base(cs[1]) == "size_t"
            and _ptr_depth(cs[1]) == 0
            and _ptr_depth(ret) == 1
            and _base(ret) in structs
        ):
            bread.setdefault(_base(ret), []).append(fn["name"])
        if (
            len(cs) == 3
            and _base(ret) == "uint8_t"
            and _ptr_depth(ret) == 1
            and _ptr_depth(cs[0]) == 1
            and _base(cs[0]) in structs
            and _base(cs[1]) in ("uint8_t", "unsigned char")
            and _ptr_depth(cs[1]) == 0
            and _base(cs[2]) == "size_t"
            and _ptr_depth(cs[2]) == 1
        ):
            bwrite.setdefault(_base(cs[0]), []).append(fn["name"])

    out: dict[str, dict] = {}
    for base, s in enc.items():
        dec = {e: choose(c, base, dec_suffix[e]) for e, c in s["decoders"].items()}
        # A class having an EWKT writer is spatial: it writes its text as WKT, through
        # ``*_as_text``, whose E twin ``*_as_ewkt`` writes it with the SRID, and every
        # other class through ``*_out``.
        spatial = "ewkt" in s["encoders"]
        encd = {
            e: (
                choose(c, base, "_as_text" if spatial else "_out", spatial)
                if e == "text"
                else choose(c, base, enc_suffix[e])
            )
            for e, c in s["encoders"].items()
        }
        in_e, out_e = wire_pair(dec, encd)
        out[base] = {
            "encodings": sorted(s["encodings"]),
            "decoders": dec,
            "encoders": encd,
            "in": dec.get(in_e) if in_e else None,
            "out": encd.get(out_e) if out_e else None,
            "in_aux": s["decoders"][in_e][dec[in_e]] if in_e else [],
            "out_aux": s["encoders"][out_e][encd[out_e]] if out_e else [],
        }
        if base in bread and base in bwrite:
            out[base]["bytes"] = {
                "decoder": choose(dict.fromkeys(bread[base]), base, "_from_wkb"),
                "encoder": choose(dict.fromkeys(bwrite[base]), base, "_as_wkb"),
            }
    return out


def classify_category(fn: dict) -> str:
    name = fn["name"]
    ret = fn["returnType"]["canonical"]

    if _LIFECYCLE_RE.match(name):
        return "lifecycle"
    if _INDEX_RE.match(name):
        return "index"
    if any(rx.search(name) for rx in _IO_RE):
        return "io"
    if _AGG_RE.search(name):
        return "aggregate"
    if _PREDICATE_RE.search(name) or _base(ret) in _BOOL_BASES:
        return "predicate"
    if _CONSTRUCTOR_RE.search(name):
        return "constructor"
    if _SETOP_RE.match(name):
        return "setop"
    if _CONVERSION_RE.search(name):
        # The two share their names (``_as_``, ``_from_``): the doxygen group tells a value
        # written in a format, ``geo_as_svg``, from one turned into another type
        return "io" if (fn.get("group") or "").endswith("_inout") else "conversion"
    if _ACCESSOR_RE.search(name):
        return "accessor"
    return "transformation"


# MEOS splits its API into a public *user* surface and an *internal* programmer
# surface. The single authored signal for that split is the doxygen `@ingroup`:
# a function is public iff it carries a group that is not `meos_internal_*`; a
# function with no group, or a `meos_internal_*` group, is internal. This ties
# the binding/network surface to the reference manual — the two derive from one
# human-authored tag and cannot drift.


def _string_size(fn: dict):
    """The name of the ``size_t *`` through which ``char *f(.., size_t *size_out)``
    writes the size of the string it returns, its terminating null character
    included, when its ``shape.outParams`` lists it as its last parameter; else None.
    The size is set aside as the presence flag of #_outparam is: no input, it is read
    back with the result."""
    ps = fn.get("params", [])
    ret = fn["returnType"]["canonical"]
    if not ps or _base(ret) != "char" or _ptr_depth(ret) != 1 or "const" in ret:
        return None
    last = ps[-1]
    out = set((fn.get("shape") or {}).get("outParams") or ())
    if last["name"] in out and _base(last["canonical"]) == "size_t" and _ptr_depth(last["canonical"]) == 1:
        return last["name"]
    return None


def _outparam(fn: dict, enums: set, type_encodings: dict):
    """A MEOS accessor of the form ``bool f(.., T *result)`` returns its
    value through a trailing out-parameter, with the ``bool``/``int`` return
    (or ``void``) as a presence flag. Two safe shapes:

    - ``scalar``: ``T *result`` where ``T`` is a JSON scalar.
    - ``opaque``: ``T **result`` where ``T`` has an encoder (serialised).

    Returns ``(leading_params, outparam, mode)`` or ``(None, None, None)``.
    """
    ps = fn.get("params", [])
    ret = fn["returnType"]["canonical"]
    if not ps or _ptr_depth(ret) != 0 or _base(ret) not in ("bool", "_Bool", "int", "void"):
        return None, None, None
    last = ps[-1]
    if last["name"] not in ("result", "value"):
        return None, None, None
    c = last["canonical"]
    if _ptr_depth(c) == 1:
        pointee = c.replace("const", "").replace("*", "").strip()
        sw = _scalar_wire(pointee, enums)
        if sw is not None and sw.get("kind") == "json":
            return ps[:-1], last, "scalar"
    elif _ptr_depth(c) == 2:
        te = type_encodings.get(_base(c))
        if te and te.get("out"):
            return ps[:-1], last, "opaque"
    return None, None, None


def _array_param(params: list, type_encodings: dict):
    """A MEOS builder takes an element array as a ``(Elem **arr, int count)``
    pair. Detect the first such pair whose element type is decodable, so the
    array can be projected as a JSON list (the ``count`` is then implicit).
    Returns ``(arr_index, count_index)`` or ``(None, None)``.
    """
    for i, p in enumerate(params):
        c = p["canonical"]
        if _ptr_depth(c) == 2 and p["name"] not in ("result", "value") and i + 1 < len(params):
            te = type_encodings.get(_base(c))
            nxt = params[i + 1]["canonical"]
            if te and te.get("in") and _base(nxt) == "int" and _ptr_depth(nxt) == 0:
                return i, i + 1
    return None, None


def _array_return(fn: dict, type_encodings: dict):
    """A MEOS accessor that returns a freshly-allocated element array as
    ``Elem **f(.., int *count)`` (e.g. ``temporal_sequences``). The element
    type must be encodable. Returns ``(count_param_name, elem_base)`` or
    ``(None, None)``.
    """
    ret = fn["returnType"]["canonical"]
    if _ptr_depth(ret) != 2:
        return None, None
    rb = _base(ret)
    te = type_encodings.get(rb)
    if not (te and te.get("out")):
        return None, None
    cnt = [
        p
        for p in fn.get("params", [])
        if _ptr_depth(p["canonical"]) == 1
        and _base(p["canonical"]) in ("int", "long")
        and p["name"] in ("count", "n", "nvalues", "size", "npoints")
    ]
    if len(cnt) != 1:
        return None, None
    return cnt[0]["name"], rb


def _counted_array_return(fn: dict, type_encodings: dict, params: list, count_i):
    """The array a function returns as long as an array argument, as
    ``shape.arrayReturn`` states it when its ``lengthFrom`` is a by-value parameter
    (``temparr_round(Temporal **temp, int count, int maxdd)`` returns ``count``
    values). Returns ``(length_param, elem_base, refusal)``.

    The response holds one encoded element per element of the request's array, so the
    return is served as #_array_return serves one, an array of encodable element
    pointers, when its length is the length #_array_param gives the request's array
    (``params[count_i]``). An array whose length is that of an argument the request
    does not carry as an array cannot be read back at its length, and is refused
    naming that argument (``stboxarr_round`` reads ``boxarr`` as one box); an array of
    elements that are not encodable pointers is refused naming the return. A function
    with no such ``arrayReturn`` is ``(None, None, None)``, and #assess reads its
    return as any other."""
    ar = (fn.get("shape") or {}).get("arrayReturn") or {}
    length = (ar.get("lengthFrom") or {}).get("name")
    by_value = {p["name"] for p in fn.get("params", []) if _ptr_depth(p["canonical"]) == 0}
    if length not in by_value:
        return None, None, None
    ret = fn["returnType"]["canonical"]
    if count_i is None or params[count_i]["name"] != length:
        source = next(
            (
                a["param"]
                for a in (fn.get("shape") or {}).get("inputArrays") or ()
                if a["lengthFrom"].get("name") == length
            ),
            length,
        )
        return length, None, f"array-or-out-param:{source}"
    te = type_encodings.get(_base(ret))
    if _ptr_depth(ret) != 2:
        return length, None, f"unsupported-return:{ret}"
    if not (te and te.get("out")):
        return length, None, f"no-encoder:{_base(ret)}"
    return length, _base(ret), None


def _reader_of_sql_type(te, sql_types):
    """(reader, its trailing inputs, the encodings it reads) of a parameter of the class
    ``te`` that keys its readers by SQL type, for a parameter every SQL signature passes
    one SQL type: GSERIALIZED states no reader of its own, since a text reader cannot tell
    a geometry from a geography, and reads a geometry through geom_from_ewkt and a
    geography through geog_from_ewkt. The encoding is the one #wire_pair takes of that
    SQL type's readers, as #_codec of parser/sqltypes.py takes a SQL type's reader. None
    for a parameter of several SQL types or of none."""
    if not te or not sql_types or len(sql_types) != 1:
        return None
    (sql,) = sql_types
    dec = {e: r[sql] for e, r in (te.get("readers") or {}).items() if sql in r}
    in_e, _ = wire_pair(dec, te.get("encoders") or {})
    if not in_e:
        return None
    return (dec[in_e], te["readerAux"][in_e][sql], [e for e in te["encodings"] if e in dec and e in _STRING_ENCODINGS])


def assess(fn: dict, type_encodings: dict, enums: set, param_sql: dict | None = None) -> tuple:
    """Return ``(network, wire)`` for one function.

    Exposable over a stateless endpoint iff every parameter can be decoded
    from the request and the return can be encoded into the response.
    Pointer-to-scalar parameters (arrays / out-params) and opaque types
    lacking an in/out function make it non-exposable; the reason is recorded.
    A parameter of a class with no reader of its own reads through the reader
    of the SQL type ``param_sql`` (C parameter: its SQL types) passes it
    (#_reader_of_sql_type).
    """
    reasons: list[str] = []
    wire_params = []

    out_lead, out_p, out_mode = _outparam(fn, enums, type_encodings)
    eff = out_lead if out_p is not None else fn.get("params", [])
    size_out = _string_size(fn)
    if size_out is not None:
        eff = eff[:-1]
    arr_i, count_i = _array_param(eff, type_encodings)
    ret_count_name, ret_elem = _array_return(fn, type_encodings)
    ret_count_i = (
        next((i for i, p in enumerate(eff) if p["name"] == ret_count_name), None) if ret_elem is not None else None
    )
    ret_length, counted_elem, counted_refusal = (
        _counted_array_return(fn, type_encodings, eff, count_i)
        if ret_elem is None and out_p is None
        else (None, None, None)
    )

    for idx, p in enumerate(eff):
        if idx in (count_i, ret_count_i):
            continue  # array length is implicit
        c = p["canonical"]
        if idx == arr_i:
            elem = type_encodings[_base(c)]
            wire_params.append(
                {
                    "name": p["name"],
                    "kind": "array",
                    "count_param": eff[count_i]["name"],
                    "element": {
                        "kind": "serialized",
                        "cType": " ".join(c.replace("*", " ").split()) + " *",
                        "decode": elem["in"],
                        "decode_aux": elem.get("in_aux", []),
                        "encodings": _wire_encodings(elem),
                    },
                }
            )
            continue
        scalar = _scalar_wire(c, enums)
        if scalar is not None:
            wire_params.append({"name": p["name"], **scalar})
            continue
        if _is_scalar_pointer(c, enums):
            reasons.append(f"array-or-out-param:{p['name']}")
            wire_params.append({"name": p["name"], "kind": "unsupported"})
            continue
        base = _base(c)
        te = type_encodings.get(base)
        if te and te["in"]:
            wire_params.append(
                {
                    "name": p["name"],
                    "kind": "serialized",
                    "cType": c,
                    "decode": te["in"],
                    "decode_aux": te.get("in_aux", []),
                    "encodings": _wire_encodings(te),
                }
            )
        elif reader := _reader_of_sql_type(te, (param_sql or {}).get(p["name"])):
            decode, decode_aux, encodings = reader
            wire_params.append(
                {
                    "name": p["name"],
                    "kind": "serialized",
                    "cType": c,
                    "decode": decode,
                    "decode_aux": decode_aux,
                    "encodings": encodings,
                }
            )
        else:
            reasons.append(f"no-decoder:{base}")
            wire_params.append({"name": p["name"], "kind": "unsupported"})

    ret = fn["returnType"]["canonical"]
    if out_p is not None:
        # a bool/int C return is a presence flag; void = always present
        presence = _base(ret) in ("bool", "_Bool", "int")
        if out_mode == "scalar":
            pointee = out_p["canonical"].replace("const", "").replace("*", "").strip()
            wire_result = {
                **_scalar_wire(pointee, enums),  # kind:"json", json:…
                "from_outparam": out_p["name"],
                "out_ctype": out_p["canonical"],
                "presence_return": presence,
            }
        else:  # opaque T **result
            te = type_encodings[_base(out_p["canonical"])]
            wire_result = {
                "kind": "serialized",
                "cType": out_p["canonical"],
                "encode": te["out"],
                "encode_aux": te.get("out_aux", []),
                "encodings": _wire_encodings(te),
                "from_outparam": out_p["name"],
                "out_ctype": out_p["canonical"],
                "presence_return": presence,
            }
        scalar = "handled"
    elif ret_elem is not None:
        te = type_encodings[ret_elem]
        wire_result = {
            "kind": "array",
            "element": {
                "kind": "serialized",
                "cType": " ".join(ret.replace("*", " ").split()) + " *",
                "encode": te["out"],
                "encode_aux": te.get("out_aux", []),
                "encodings": _wire_encodings(te),
            },
            "count_outparam": ret_count_name,
        }
        scalar = "handled"
    elif counted_elem is not None:
        te = type_encodings[counted_elem]
        wire_result = {
            "kind": "array",
            "element": {
                "kind": "serialized",
                "cType": " ".join(ret.replace("*", " ").split()) + " *",
                "encode": te["out"],
                "encode_aux": te.get("out_aux", []),
                "encodings": _wire_encodings(te),
            },
            "count_param": ret_length,
        }
        scalar = "handled"
    elif counted_refusal is not None:
        reasons.append(counted_refusal)
        wire_result = {"kind": "unsupported"}
        scalar = "handled"
    else:
        scalar = _scalar_wire(ret, enums)
    if scalar == "handled":
        pass
    elif scalar is not None:
        wire_result = scalar if size_out is None else {**scalar, "size_outparam": size_out}
    elif _is_scalar_pointer(ret, enums):
        reasons.append(f"unsupported-return:{ret}")
        wire_result = {"kind": "unsupported"}
    else:
        base, depth = _base(ret), _ptr_depth(ret)
        te = type_encodings.get(base)
        if depth <= 1 and te and te["out"]:
            wire_result = {
                "kind": "serialized",
                "cType": ret,
                "encode": te["out"],
                "encode_aux": te.get("out_aux", []),
                "encodings": _wire_encodings(te),
            }
        else:
            reasons.append(f"no-encoder:{base}" if depth == 1 else f"unsupported-return:{ret}")
            wire_result = {"kind": "unsupported"}

    if fn["category"] in ("lifecycle", "index"):
        reasons.insert(0, fn["category"])
    if fn.get("api") == "internal":
        reasons.insert(0, "internal")

    exposable = not reasons
    network = {
        "exposable": exposable,
        "method": "POST" if exposable else None,
        "reason": None if exposable else "; ".join(dict.fromkeys(reasons)),
    }
    return network, {"params": wire_params, "result": wire_result}


def enrich_idl(idl: dict) -> dict:
    """Augment ``idl`` in place with service-projection metadata."""
    functions = idl.get("functions", [])
    struct_names = {s["name"] for s in idl.get("structs", [])}
    enum_names = {e["name"] for e in idl.get("enums", [])}

    # An opaque type is any *named* pointer type that is not a scalar / enum
    # / string. Beyond parsed structs this also covers reconciled
    # PostgreSQL/PostGIS types (`Interval`, `GBOX`, ...) so their own in/out
    # wrappers can register a codec instead of being dead `no-decoder`s.
    _scalarish = _INT_BASES | _FLOAT_BASES | _BOOL_BASES | _STRING_PTR_BASES | enum_names | {"void", "text"}
    # A named type passed by value that is no scalar is PostgreSQL's
    # (`TimestampTz`, `DateADT`, `TimeADT`, `Timestamp`): the slot keeps the name,
    # as #normalize_canonical of parser/typerecover.py states it, and the type
    # registers a codec from its own in/out functions like an opaque one.
    opaque_names = set(struct_names)
    value_names = set()
    for fn in functions:
        for c in [fn["returnType"]["canonical"]] + [p["canonical"] for p in fn.get("params", [])]:
            b = _base(c)
            if b and b not in _scalarish:
                opaque_names.add(b)
                if _ptr_depth(c) == 0:
                    value_names.add(b)

    type_encodings = build_type_encodings(functions, opaque_names, frozenset(value_names))

    for fn in functions:
        group = fn.get("group")
        fn["api"] = "internal" if (not group or group.startswith("meos_internal_")) else "public"
        fn["category"] = classify_category(fn)
        network, wire = assess(fn, type_encodings, enum_names)
        fn["network"] = network
        fn["wire"] = wire

    for struct in idl.get("structs", []):
        te = type_encodings.get(struct["name"])
        if te:
            struct["serialization"] = {
                "encodings": te["encodings"],
                "in": te["in"],
                "out": te["out"],
            }
    idl["typeEncodings"] = type_encodings

    counts: dict[str, int] = {}
    for fn in functions:
        counts[fn["category"]] = counts.get(fn["category"], 0) + 1
    public = [fn for fn in functions if fn["api"] == "public"]
    idl["enrichment"] = {
        "categoryCounts": counts,
        "publicFunctions": len(public),
        "internalFunctions": len(functions) - len(public),
        # Internal functions are policy-excluded, so this equals the
        # public-exposable count — the meaningful parity numerator.
        "exposableFunctions": sum(1 for fn in functions if fn["network"]["exposable"]),
    }
    return idl


def restate_wire(idl: dict) -> dict:
    """Restate each function's ``network`` and ``wire``, and the exposable count, from
    ``idl["typeEncodings"]`` as it stands, through #assess as #enrich_idl first states
    them. #state_type_encodings of parser/codecs.py settles each class's codec after
    enrich (``Temporal`` reads through ``temporal_from_hexwkb``, not enrich's
    ``tbigint_in``), so a wire read before it names codecs the catalog no longer
    states."""
    enum_names = {e["name"] for e in idl.get("enums", [])}
    # A class stating ``through`` (``TInstant``: ``Temporal``) crosses the wire in the
    # codec of that class, as #state_type_encodings of parser/codecs.py states it.
    stated = idl.get("typeEncodings", {})
    type_encodings = {cls: stated.get(te["through"], te) if "through" in te else te for cls, te in stated.items()}
    # The SQL signatures are in by now, so a parameter of a class that keys its readers by
    # SQL type (GSERIALIZED) reads through the reader of the SQL type its signatures pass.
    # parser/sqltypes.py reads this module, so it is read here.
    from parser.sqltypes import param_sql_types

    functions = idl.get("functions", [])
    for fn in functions:
        fn["network"], fn["wire"] = assess(fn, type_encodings, enum_names, param_sql_types(fn))
    idl["enrichment"]["exposableFunctions"] = sum(1 for fn in functions if fn["network"]["exposable"])
    return idl
