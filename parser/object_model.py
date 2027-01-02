"""The implicit MEOS object model, made explicit — codegen source of truth.

`meta/object-model.json` is the curated, authoritative lattice (the class
tree, its prefixes, the closed-algebra companion hierarchies, the error
contract). Folding it into the catalog means every binding/engine derives
the *identical* classes and methods from one mapping instead of
re-curating the implicit C convention by hand.

This is curated canonical data, not a heuristic: classes are preserved
verbatim and only *derived* lookups are added — children/depth/ancestors
of the tree, the assignment of each catalog function to the class it is a
method of (by the MEOS prefix convention, longest-match — equivalence by
construction, the method *is* the C function), and the reverse index. No
class is invented; a function with no prefix match is recorded honestly as
unclassified with a reason, never force-fitted.

The error contract (`raises`) is derived by a static scan of the
MobilityDB sources when available; if they are not, it degrades to an
honest `source-unavailable` signal rather than an empty-set claim — the
same philosophy as portable_parity.py.

Pure dict → dict plus an optional text scan; no libclang.
"""

import json
import os
import re
from pathlib import Path

from parser.typerelations import (
    MEOSTYPE_PARAM,
    locate_catalog,
    temptype_basetypes,
    type_camel_names,
    type_names,
    type_relations,
)
from parser.typescope import sql_spellings


def find_mobilitydb_src(headers_dir: Path | None = None) -> Path | None:
    """Resolve the MobilityDB C source root for the error scan / drift gate.

    First existing of: $MOBILITYDB_SRC, the checkout $MDB_SRC_ROOT names, the
    sparse-checkout ``_mobilitydb/meos/src``, or the ``src`` sibling of the
    headers dir.  Returns None when no source tree is available — callers must
    degrade to an honest signal, never fabricate.

    ``MDB_SRC_ROOT`` is the checkout the provisioning hands the parse, and it is
    consulted because the directory name is the provisioner's to choose: the CI
    action checks MobilityDB out as ``_mobilitydb_src`` while the probe below
    names ``_mobilitydb``, so a resolver that knows only the literal name reports
    no source over a tree that is present, and every catalog it derives silently
    loses what the source carries.
    """
    candidates = []
    env = os.environ.get("MOBILITYDB_SRC")
    if env:
        candidates.append(Path(env))
    root = os.environ.get("MDB_SRC_ROOT")
    if root:
        candidates.append(Path(root) / "meos" / "src")
    candidates.append(Path("_mobilitydb") / "meos" / "src")
    if headers_dir is not None:
        candidates.append(Path(headers_dir).parent / "src")
    for c in candidates:
        if c.exists() and (c / "temporal" / "meos_catalog.c").exists():
            return c
    return None


_SUBTYPE_SUFFIX = [("seqset", "SeqSet", "TSequenceSet"), ("seq", "Seq", "TSequence"), ("inst", "Inst", "TInstant")]

# Extra real prefixes for concrete collection nodes whose C prefix is not the
# lower-cased node name (verified against the headers, not guessed).
_COMPANION_PREFIX_ALIASES: dict[str, list[str]] = {}


#: The roles whose first parameter is the value the method is called on. A
#: constructor builds one out of something else and an aggregate takes the
#: accumulator, so neither says what the class's instances are.
_RECEIVER_ROLES = frozenset({"accessor", "predicate", "conversion", "restriction", "output"})

_QUALIFIER_RE = re.compile(r"\b(?:const|struct)\b")

#: What a class's instances are never a pointer to. A `char *` is a string in
#: every binding and a scalar pointer is a buffer or an out-parameter, so
#: neither says anything about the type a class stands for.
_NOT_A_CLASS_POINTEE = frozenset(
    {
        "char",
        "void",
        "bool",
        "int",
        "int8",
        "int8_t",
        "uint8",
        "uint8_t",
        "short",
        "int16",
        "int16_t",
        "uint16",
        "uint16_t",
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


def _pointee(c_type: str) -> str | None:
    """The type a single-pointer C declaration points at, or None."""
    bare = _QUALIFIER_RE.sub("", c_type).strip()
    if bare.endswith("*") and bare.count("*") == 1:
        return bare[:-1].strip()
    return None


def _slot_pointee(slot: dict) -> str | None:
    """The type a parameter or return points at, as #_pointee reads it, from the
    type it is declared as or, where that is a typedef naming a pointer, from
    its canonical spelling: ``numeric_out(Numeric num, ...)`` declares a
    ``Numeric``, which is a ``struct NumericData *``, so it points at a
    NumericData."""
    declared = slot.get("cType") or slot.get("c") or ""
    return _pointee(declared) or _pointee(slot.get("canonical") or "")


def _slot_value_type(slot: dict) -> str | None:
    """The type a parameter or return carries by value, the by-value sibling of
    #_slot_pointee: the typedef the slot names (`h3index_out(H3Index cell)`
    takes an H3Index, which the slot's cType states as its width, uint64_t),
    else its declared type when that is no pointer."""
    if slot.get("typedef"):
        return slot["typedef"]
    declared = _QUALIFIER_RE.sub("", slot.get("cType") or slot.get("c") or "").strip()
    return declared if declared and "*" not in declared else None


def _byvalue_classes(model: dict) -> set:
    """The companion leaves the model marks `byValue`, read over the families
    #_companion_families names: classes whose values MEOS passes by value, so
    their C type is no pointer."""
    return {
        name
        for fam in _companion_families(model)
        for name, spec in model["companions"][fam]["nodes"].items()
        if not name.startswith("_") and spec.get("byValue")
    }


def _companion_families(model: dict) -> list:
    """The companion hierarchies the model carries, in file order.

    Read from the model rather than named here, so a hierarchy it gains is
    classified, trees derived and published with no edit in this file.
    """
    return [k for k in model["companions"] if not k.startswith("_")]


_MEOS_ERROR_RE = re.compile(r"\bmeos_error\s*\(\s*[^,]+,\s*([A-Z][A-Z0-9_]+)")
_ENSURE_CALL_RE = re.compile(r"\b(ensure_[a-z0-9_]+)\s*\(")
_FUNC_SIG_RE = re.compile(r"^([A-Za-z_][\w \t\*]*?\b)?([A-Za-z_]\w*)\s*\(")


def _tree(nodes: dict) -> dict:
    """Add children/depth/ancestors to a {name: {parent: ...}} node map."""
    children = {n: [] for n in nodes}
    for n, spec in nodes.items():
        p = spec.get("parent")
        if p:
            children[p].append(n)

    def ancestors(n):
        chain, p = [], nodes[n].get("parent")
        while p:
            chain.append(p)
            p = nodes[p].get("parent")
        return chain

    for n, spec in nodes.items():
        spec["children"] = sorted(children[n])
        anc = ancestors(n)
        spec["ancestors"] = anc
        spec["depth"] = len(anc)
    return nodes


def _candidates(model: dict) -> list:
    """All (prefix, target) pairs, longest prefix first.

    target = {"class", "scope", "axis"}.  Compound <leaf><subtype> prefixes
    map to the concrete leaf×subtype class (a constructor/accessor of it).
    """
    out = []
    lat = {k: v for k, v in model["lattice"].items() if not k.startswith("_")}
    for name, spec in lat.items():
        scope = {"root": "superclass", "abstract": "family", "leaf": "exact"}[spec["kind"]]
        for pref in spec.get("prefixes", []):
            out.append((pref, {"class": name, "scope": scope, "axis": "typeFamily"}))
            if spec["kind"] == "leaf":
                for tok, suf, _sub in _SUBTYPE_SUFFIX:
                    out.append(
                        (
                            pref + tok,
                            {
                                "class": name + suf,
                                "scope": "constructor",
                                "axis": "concrete",
                                "concreteOf": name,
                                "subtype": _sub,
                            },
                        )
                    )
            elif spec["kind"] == "abstract":
                # The constructor of a subtype of an abstract class (`tpointinst_make`,
                # a point instant from a geometry and a timestamp) builds the leaf its
                # value decides (a geography makes a TGeogPointInst), so no product
                # class names it: it is a constructor of the abstract class itself,
                # whose value the binding's factory wraps in its concrete class.
                for tok, _suf, _sub in _SUBTYPE_SUFFIX:
                    out.append(
                        (
                            pref + tok,
                            {
                                "class": name,
                                "scope": "constructor",
                                "axis": "concrete",
                                "concreteOf": name,
                                "subtype": _sub,
                            },
                        )
                    )
    for v in model["axes"]["subtype"]["values"]:
        if v["prefix"]:
            out.append((v["prefix"], {"class": v["class"], "scope": "subtype", "axis": "subtype"}))
    for fam in _companion_families(model):
        fnodes = {k: x for k, x in model["companions"][fam]["nodes"].items() if not k.startswith("_")}
        for name, spec in fnodes.items():
            prefs = list(spec.get("prefixes", []))
            if spec["kind"] == "leaf":
                prefs += _COMPANION_PREFIX_ALIASES.get(name, [name.lower()])
            # A class reached by the functions of several families that have the
            # same members states the suffix each family's members carry, as the
            # members of a value box carry the value type (#_value_box_suffix):
            # `tspatial_stats_make` is NDStats.make and `geo_stats_make`
            # NDStats.makeGeo.
            suffixes = spec.get("memberSuffixes", {})
            for pref in prefs:
                target = {"class": name, "scope": "companion", "axis": fam.lower()}
                if pref in suffixes:
                    target["memberSuffix"] = suffixes[pref]
                out.append((pref, target))
    # The bounding box of a leaf's values: a `bbox` relation of the algebra
    # (TNumber -> TBox) makes `<leaf prefix>box` a prefix of the box class for
    # each leaf below its source, so `tintbox_expand` is a TBox member, named
    # with the leaf's value type (#_value_box_suffix).
    for rel in model.get("algebra", {}).get("relations", []):
        if rel.get("relation") != "bbox":
            continue
        for name, spec in lat.items():
            if spec["kind"] != "leaf" or rel["from"] not in _lattice_ancestors(name, lat):
                continue
            for pref in spec.get("prefixes", []):
                out.append(
                    (
                        pref + "box",
                        {
                            "class": rel["to"],
                            "scope": "companion",
                            "axis": "valueBox",
                            "valueOf": name,
                            "valueToken": pref,
                        },
                    )
                )
    # The ever and always forms of a class's members: MEOS writes the letter of
    # ever (`e`) or always (`a`) before the class token (`eraster_value`, the ever
    # form of `raster_value`), so `e<prefix>` and `a<prefix>` are prefixes of the
    # class the plain prefix names, and #_ever_always_ooname keeps the letter on the
    # member, beside the plain form's (Raster.eValue beside Raster.value), as
    # `ever_eq` is everEq beside eq.
    for pref, target in list(out):
        if target.get("valueToken") or "concreteOf" in target:
            continue
        for letter in ("e", "a"):
            out.append((letter + pref, dict(target, everAlways=letter, basePrefix=pref)))
    out.sort(key=lambda kv: len(kv[0]), reverse=True)
    return out


def _ever_always_ooname(fn_name: str, cls: str, target: dict) -> str:
    """The member name of the ever or always form of a class's member: the letter
    the target states (#_candidates) before the name #_ooname gives the plain form,
    so `araster_tile_value` is aTileValue as `raster_tile_value` is tileValue."""
    base = _ooname(fn_name[1:], cls, target["basePrefix"])
    return target["everAlways"] + base[:1].upper() + base[1:]


def _lattice_ancestors(name: str, lat: dict) -> list:
    """The parent chain of a lattice class, nearest first, as #_ancestors_of walks
    a class's parents."""
    chain, p = [], lat[name].get("parent")
    while p:
        chain.append(p)
        p = lat[p].get("parent")
    return chain


def _value_box_suffix(prefix: str) -> str:
    """The value type a member of a leaf's box names: the SQL name of the leaf's
    type without its `t`, with only its first letter in uppercase, as a type is
    written in every member name (`tbigint` is Bigint, never the class's BigInt),
    so tintbox_expand, tbigintbox_expand and tfloatbox_expand are TBox.expandInt,
    TBox.expandBigint and TBox.expandFloat, apart in a binding without
    overloading, as the member names #_ooname derives stay apart."""
    token = prefix[1:] if prefix.startswith("t") else prefix
    return token[:1].upper() + token[1:]


def _classify(fn_name: str, candidates: list):
    for pref, target in candidates:
        if fn_name == pref or fn_name.startswith(pref + "_"):
            return pref, target
    return None, None


def _operator_receiver(param: dict, cls: str, ctypes: dict) -> bool:
    """Whether a parameter is a value of the class: a single pointer to the C
    type the class's instances are (see #_class_ctypes)."""
    return bool(ctypes.get(cls)) and _slot_pointee(param) == ctypes[cls]


def _classify_operator(fn: dict, candidates: list, ctypes: dict):
    """The class and entry of an operator the prefix rule does not reach.

    MEOS names an operator ``<op>_<left>_<right>`` (``ever_eq_tfloat_float``,
    ``left_stbox_stbox``, ``union_span_span``) or ``<op>_<operand>``
    (``tnot_tbool``), each type token the prefix of a class or a base type, so no
    class prefix starts the name and #_classify leaves it out. The receiver is the
    type of the FIRST parameter and the member is the leading verb, the name cut
    at its first type token (``ever_eq_tfloat_float`` -> ``everEq``), as #_ooname
    camelCases a member: the receiver-typed rule, so a class's operator is the
    value its first parameter is. The type tokens are read with the same
    candidates #_classify reads, and the parameter must really be a value of that
    class, so a conversion such as ``timestamptz_to_stbox``, whose first
    parameter is a timestamp, stays unclassified.

    Where the first operand is no class value (``sub_float_tfloat``, a float
    minus a temporal float) the call is the operation REFLECTED onto the right
    operand, and its member is ``r`` and the operation as two words (``rSub``,
    ``rAdd``), as #_camel writes ``r_sub``, so it never shares a name with
    ``sub_tfloat_float``, which computes the other difference, and every class
    spells it alike, whatever its SQL function (``rasterSub``, ``tSub``).

    The entry states which operand the receiver is and the other operand's type
    token, so a binding without overloading can tell the members of one name
    apart by what they take.
    """
    name = fn["name"]
    params = fn.get("params") or []
    parts = name.split("_")
    for i in range(1, len(parts)):
        op, tail = "_".join(parts[:i]), "_".join(parts[i:])
        pref, tgt = _classify(tail, candidates)
        if tgt is None:
            continue
        other = tail[len(pref) + 1 :]
        if other and len(params) < 2:
            continue
        if not other and len(params) != 1:
            continue
        if params and _operator_receiver(params[0], tgt["class"], ctypes):
            return tgt["class"], _operator_entry(fn, op, "left", other)
    # A point operand: MEOS spells a geometry operand `point` where the
    # operation takes a point (``bearing_point_tpoint``, after its SQL wrapper
    # Bearing_point_tpoint), which is the `geo` token of #_classify. It is read
    # so only where a whole type token follows it, ``point`` or a class's, so
    # ``line_point_n`` and ``quadbin_point_to_cell`` stay unclassified.
    if len(params) >= 2:
        for i in range(1, len(parts) - 1):
            if parts[i] != _POINT_TOKEN:
                continue
            other = "_".join(parts[i + 1 :])
            opref, _ = _classify(other, candidates)
            if other != _POINT_TOKEN and opref != other:
                continue
            pref, tgt = _classify("geo_" + other, candidates)
            if tgt is not None and pref == "geo" and _operator_receiver(params[0], tgt["class"], ctypes):
                return tgt["class"], _operator_entry(fn, "_".join(parts[:i]), "left", other)
    # Reflected: the class token is the LAST type token and its value the
    # second parameter, the first being no class value.
    if len(params) == 2 and not any(_operator_receiver(params[0], c, ctypes) for c in ctypes):
        for j in range(len(parts) - 1, 1, -1):
            tail = "_".join(parts[j:])
            pref, tgt = _classify(tail, candidates)
            if tgt is None or pref != tail:
                continue
            if not _operator_receiver(params[1], tgt["class"], ctypes):
                continue
            op, other = "_".join(parts[: j - 1]), parts[j - 1]
            return tgt["class"], _operator_entry(fn, "r_" + op, "right", other)
    return None


def _sql_type_classes(model: dict) -> dict:
    """``{SQL type: class}`` for every class that stands for ONE MEOS type: its
    SQL type is that type's name, the constant without its ``T_`` lower-cased, as
    ``meos_catalog.c`` writes it (``T_INTSET`` is ``intset``)."""
    out = {}
    lat = {k: v for k, v in model["lattice"].items() if not k.startswith("_")}
    for name, spec in lat.items():
        tts = spec.get("temptypes") or []
        if spec.get("kind") == "leaf" and len(tts) == 1:
            out[tts[0][2:].lower()] = name
    for fam in _companion_families(model):
        for name, spec in model["companions"][fam]["nodes"].items():
            if not name.startswith("_") and spec.get("temptype"):
                out[spec["temptype"][2:].lower()] = name
    return out


def _sql_receiver_class(fn: dict, entry: dict, sql_classes: dict, parents: dict) -> str | None:
    """The nearest class common to every type the SQL signatures of an operator
    call it on, or None.

    The receiver-typed rule reads the receiver from the C parameter, and a C
    collection is generic: ``contains_set_int`` and ``contains_set_float`` both take
    a ``Set *`` and a number, so both land on Set and no argument tells them apart.
    The SQL signatures say which set each is for (``intset``, ``floatset``). The
    receiver is the parameter #_classify_operator named; ``sqlArgParams`` puts a
    signature's arguments in its own order (``distance_set_float`` is also
    ``distance(float, floatset)``). Every MEOS type has the same spelling in
    PostgreSQL, so the SQL type names the class once its type modifier is dropped
    (``geometry(Point)`` is ``geometry``).

    This is the template instantiated: Set, Span, SpanSet and Temporal stand for
    the types they are templates of, and the signatures name which of those an
    operator is for. Signatures naming several instantiations answer the nearest
    class common to them: ``contains_set_geo`` over ``geomset`` and ``geogset`` is
    GeoSet, and ``contains_span_span`` over every span type stays on Span."""
    found = _sql_classes_at(fn, 1 if entry.get("receiver") == "right" else 0, sql_classes)
    return _nearest_common(found, parents) if found else None


def _nearest_common(classes: set, parents: dict) -> str | None:
    """The nearest class every one of `classes` is or descends from."""
    chains = [[c, *_ancestors_of(c, parents)] for c in sorted(classes)]
    return next((c for c in chains[0] if all(c in ch for ch in chains[1:])), None)


def _sql_classes_at(fn: dict, at: int, sql_classes: dict) -> set | None:
    """The classes the SQL signatures of a function name for its parameter `at`,
    or None where a signature names none or a type no class stands for: the
    lookup #_sql_receiver_class makes for the receiver."""
    found = _sql_classes_by_signature(fn, at, sql_classes)
    return set(found) if found is not None else None


def _answers_receiver(fn: dict, at: int, sql_classes: dict) -> bool:
    """Whether every SQL signature of a function answers the type of its
    parameter `at`: ``expand(intspan, integer)`` answers an intspan and
    ``expand(floatspan, float)`` a floatspan, so span_expand answers the class
    of its receiver whichever span it is called on, where its C return type
    names the template (``Span *``). The receiver's class per signature is read
    as #_sql_classes_by_signature reads it, and the answer must be that same
    class in every signature."""
    receivers = _sql_classes_by_signature(fn, at, sql_classes)
    if not receivers:
        return False
    for sig, cls in zip(fn.get("sqlSignatures") or [], receivers, strict=False):
        ret = re.sub(r"\s*\(.*\)$", "", (sig.get("ret") or "").strip())
        if sql_classes.get(ret) != cls:
            return False
    return True


def _sql_return_instantiations(fn: dict, at: int, sql_classes: dict) -> list | None:
    """The class each SQL signature of a member answers for the class it is
    called on, where its C return names a template: ``spanset_span`` returns a
    ``Span *`` in C, and ``span(intspanset)`` answers an intspan,
    ``span(floatspanset)`` a floatspan. One ``{receiverClass, returnClass}`` pair
    per distinct pair, sorted, read as #_answers_receiver reads the receiver
    (#_sql_classes_by_signature) and #_sql_return_class the answer; None where a
    signature answers a type no class stands for."""
    receivers = _sql_classes_by_signature(fn, at, sql_classes)
    if not receivers:
        return None
    pairs = set()
    for sig, cls in zip(fn.get("sqlSignatures") or [], receivers, strict=False):
        ret = sql_classes.get(re.sub(r"\s*\(.*\)$", "", (sig.get("ret") or "").strip()))
        if ret is None:
            return None
        pairs.add((cls, ret))
    return [{"receiverClass": r, "returnClass": t} for r, t in sorted(pairs)]


def _collection_members(by_base: dict) -> dict:
    """``{SQL collection type: SQL spellings of its member type}`` from the
    ``byBase`` registry of #type_relations: a set is made of its base values
    (``intset`` of ``int4``, spelled ``integer`` in SQL as #sql_spellings states)
    and a span set of its spans (``tstzspanset`` of ``tstzspan``). A span is
    continuous and a temporal value a function of time, so neither is a
    collection of members and neither appears."""
    out = {}
    for base, rel in by_base.items():
        if rel.get("set"):
            out[rel["set"]] = sql_spellings({base})
        if rel.get("spanset") and rel.get("span"):
            out[rel["spanset"]] = {rel["span"]}
    return out


def _sql_named_signatures(fn: dict):
    """Each SQL signature of a function with the name it is called by, the
    signature's own ``sqlName`` where #attach_sqlfn_map states one and the
    function's ``sqlfn`` otherwise, as #_sql_operator reads a signature."""
    for sig in fn.get("sqlSignatures") or []:
        if not sig.get("retSet"):
            yield (
                sig.get("sqlName") or fn.get("sqlfn"),
                [re.sub(r"\s*\(.*\)$", "", a.strip()) for a in sig.get("args") or []],
                re.sub(r"\s*\(.*\)$", "", (sig.get("ret") or "").strip()),
            )


def _mark_collection_sizes(classes: dict, by_name: dict, function_to_class: dict, parents: dict, by_base: dict) -> int:
    """Mark ``ooSugar: "size"`` on the member counting the members of a set or a
    span set, so a binding gives the class its language's size member
    (``__len__``, ``Count``, ``size()``, ``Len()``, ``length``).

    A count is an accessor whose every SQL signature takes one collection
    #_collection_members names and answers an ``integer``; it counts the members
    when, for every collection it is called on, the n-th accessor its name pairs
    with answers that collection's member. MEOS names the pair ``num<X>s`` and
    ``<x>N`` (``numValues`` and ``valueN``, ``numSpans`` and ``spanN``), and the
    n-th accessor is a method of the count's class or of a class below it, since
    a template's count (``set_num_values`` on Set) is read through the accessor of
    each instantiation (``intset_value_n`` on IntSet). ``numTimestamps`` on a
    ``tstzspanset`` pairs with ``timestampN``, which answers a ``timestamptz``, a
    bound of a span rather than a member, so it is no size. A class carrying no
    such count inherits the one of its ancestor."""
    members = _collection_members(by_base)
    if not members:
        return 0
    nth: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for name, fn in by_name.items():
        cls = function_to_class.get(name, {}).get("class")
        if cls is None:
            continue
        for sql, args, ret in _sql_named_signatures(fn):
            if sql and len(args) == 2 and args[0] in members and args[1] == "integer":
                nth.setdefault((sql, args[0]), []).append((cls, ret))
    marked = 0
    for cls, spec in classes.items():
        for method in spec["methods"]:
            if method["role"] != "accessor" or method.get("ooExclude"):
                continue
            sigs = list(_sql_named_signatures(by_name.get(method["function"]) or {}))
            if not sigs or not all(len(a) == 1 and a[0] in members and r == "integer" for _s, a, r in sigs):
                continue
            if all(_counts_members(sql, args[0], cls, nth, members, parents) for sql, args, _r in sigs):
                method["ooSugar"] = method.get("ooSugar", []) + ["size"]
                marked += 1
    return marked


def _counts_members(sql: str | None, coll: str, cls: str, nth: dict, members: dict, parents: dict) -> bool:
    """Whether the count ``sql`` of `cls` on the collection `coll` pairs with an
    n-th accessor of `cls` or a class below it answering a member of `coll`, the
    test #_mark_collection_sizes makes of each signature."""
    m = re.fullmatch(r"num([A-Z]\w*)s", sql or "")
    if m is None:
        return False
    stem = m.group(1)
    return any(
        ret in members[coll] and (owner == cls or cls in _ancestors_of(owner, parents))
        for owner, ret in nth.get((stem[0].lower() + stem[1:] + "N", coll), [])
    )


def _sql_classes_by_signature(fn: dict, at: int, sql_classes: dict) -> list | None:
    """The class each SQL signature of a function names for its parameter `at`,
    in the order of the signatures, or None as #_sql_classes_at answers it."""
    params = fn.get("params") or []
    sigs = fn.get("sqlSignatures") or []
    if len(params) <= at or not sigs:
        return None
    pname = params[at]["name"]
    found = []
    for sig in sigs:
        args = sig.get("args") or []
        order = sig.get("sqlArgParams") or [p["name"] for p in params][: len(args)]
        if pname not in order or order.index(pname) >= len(args):
            return None
        sqltype = re.sub(r"\s*\(.*\)$", "", args[order.index(pname)].strip())
        cls = sql_classes.get(sqltype)
        if cls is None:
            return None
        found.append(cls)
    return found


def _sql_instantiations(fn: dict, entry: dict, sql_classes: dict) -> list | None:
    """The pairs of classes the SQL signatures of an operator instantiate its two
    operands to, where they name more than one pair.

    #_sql_receiver_class and #_sql_other_class each answer the nearest class
    common to what the signatures name for ONE operand, so the pairing between
    the two is lost: ``contains_tnumber_numspan`` is declared for ``(tint,
    intspan)``, ``(tbigint, bigintspan)`` and ``(tfloat, floatspan)``, and its entry
    states TNumber and Span, which also admits a TFloat with an IntSpan. Each
    pair is a member a binding with overloading can emit on its receiver class,
    calling the same C function (``TFloat.contains(FloatSpan)``), and an
    overload a binding without overloading can tell apart by both arguments."""
    at = 1 if entry.get("receiver") == "right" else 0
    receivers = _sql_classes_by_signature(fn, at, sql_classes)
    others = _sql_classes_by_signature(fn, 1 - at, sql_classes)
    if receivers is None or others is None:
        return None
    pairs = sorted(set(zip(receivers, others, strict=False)))
    if len(pairs) < 2:
        return None
    return [{"receiverClass": r, "otherClass": o} for r, o in pairs]


def _sql_other_class(fn: dict, entry: dict, sql_classes: dict, parents: dict) -> str | None:
    """The class the other operand of an operator is, instantiated as
    #_sql_receiver_class instantiates the receiver: the nearest class common to
    the types its SQL signatures name there (``tgeometry`` and ``tgeompoint`` are
    TGeo, every number span is Span, ``tstzspan`` is TsTzSpan).

    A C parameter on a template is generic too: ``acontains_geo_tgeo``,
    ``acontains_geo_tcbuffer`` and ``acontains_geo_trgeometry`` all take a
    ``Temporal *``, so a binding typing the argument from the C type cannot tell
    the three apart, while the classes they are for differ."""
    at = 0 if entry.get("receiver") == "right" else 1
    found = _sql_classes_at(fn, at, sql_classes)
    return _nearest_common(found, parents) if found else None


def _token_other_class(fn: dict, entry: dict, candidates: list, ctypes: dict) -> str | None:
    """The class the other operand's type token names, for an operator that has
    no SQL signature to instantiate it from (#_sql_other_class).

    ``mindistance_tcbuffer_tcbuffer`` is declared in ``meos_cbuffer.h`` and nowhere
    in SQL, so its signatures name nothing and its other operand, a
    ``const Temporal *``, reads as any Temporal, although its name says a TCBuffer. The token is read
    as #_classify_operator reads the receiver's: it must be a class prefix
    exactly, and the operand must really be a value of that class."""
    token = entry.get("other")
    if not token or fn.get("sqlSignatures"):
        return None
    pref, tgt = _classify(token, candidates)
    if tgt is None or pref != token:
        return None
    params = fn.get("params") or []
    at = 0 if entry.get("receiver") == "right" else 1
    if len(params) <= at or not _operator_receiver(params[at], tgt["class"], ctypes):
        return None
    return tgt["class"]


def _ancestors_of(cls: str, parents: dict) -> list:
    """The parent chain of a class, nearest first, as #_tree walks it."""
    chain, p = [], parents.get(cls)
    while p:
        chain.append(p)
        p = parents.get(p)
    return chain


def _built_of_its_arguments(fn: dict) -> bool:
    """Whether a function ``<base>_to_<type>`` builds its answer out of every
    argument it takes, so it is a constructor of the type it returns, as
    #_classify_from_base places one, whatever class prefix starts its name.

    Its name states one type token per parameter (``geo_timestamptz_to_stbox``
    takes a geometry and a timestamp, as ``int_timestamptz_to_tbox`` takes an
    integer and a timestamp), and each SQL signature is a function of two or
    more arguments named after the type it returns (``stbox(geometry,
    timestamptz)``, as ``tbox(integer, timestamptz)``). A conversion taking a
    parameter names its receiver alone (``tjsonb_to_tint``, SQL ``tint(tjsonb,
    text)``) and stays its receiver's member. A function of one argument is a
    cast, which a binding reaches from either side, and keeps its place."""
    name = fn["name"]
    if "_to_" not in name:
        return False
    head = name.rsplit("_to_", 1)[0]
    params = fn.get("params") or []
    sigs = [s for s in fn.get("sqlSignatures") or [] if not s.get("typeSupport")]
    return (
        len(params) >= 2
        and len(head.split("_")) == len(params)
        and bool(sigs)
        and all(len(s.get("args") or []) >= 2 and (s.get("sqlName") or fn.get("sqlfn")) == s.get("ret") for s in sigs)
    )


def _classify_from_base(fn: dict, candidates: list, ctypes: dict):
    """The class and entry of a constructor MEOS names ``<base>_to_<type>``.

    ``float_to_tbox``, ``float_timestamptz_to_tbox`` and ``timestamptz_to_stbox``
    build a value of the class ``<type>`` is the prefix of out of the values
    ``<base>`` names, so no class prefix starts them and #_classify leaves them
    out. The member reads ``<type>.from<Base>`` (``TBox.fromFloat``,
    ``STBox.fromTimestamptz``), the shape of the readers MEOS names
    ``<type>_from_<format>`` (``tbox_from_hexwkb`` is ``TBox.fromHexWKB``), camelCased
    as #_ooname camelCases every member. The type token must be a class prefix
    exactly, read with the candidates #_classify reads, and the function must
    answer a value of that class, so ``h3_cell_to_children``, whose last token is
    no class, stays out. The longer form of such a constructor carries the name
    of its extra parameter after the type, as MEOS names every longer form
    (``geo_rotate_origin`` beside ``geo_rotate``): ``geompoint_to_npoint_tolerance``,
    whose ``tolerance`` is a parameter, is NPoint.fromGeompointTolerance beside
    ``geompoint_to_npoint``'s NPoint.fromGeompoint."""
    name = fn["name"]
    if "_to_" not in name:
        return None
    head, tail = name.rsplit("_to_", 1)
    suffix = ""
    pref, tgt = _classify(tail, candidates)
    if tgt is not None and pref != tail and tail.startswith(pref + "_"):
        rest = tail[len(pref) + 1 :]
        if rest in {p.get("name") for p in fn.get("params") or []}:
            suffix = "_" + rest
            tail = pref
    if tgt is None or pref != tail or not head:
        return None
    cls = tgt["class"]
    if not ctypes.get(cls) or _slot_pointee(fn.get("returnType", {})) != ctypes[cls]:
        return None
    entry = {
        "function": name,
        "role": "constructor",
        "scope": "fromBase",
        "backing": name,
        "ooName": _camel("from_" + head + suffix),
    }
    if fn.get("api") != "public":
        entry["ooExclude"] = True
    return cls, entry


_ARRAY_WRITER_RE = re.compile(r"([a-z0-9]+)arr_\w+")


def _classify_array_writer(fn: dict, classes: dict, candidates: list):
    """The class and entry of a function writing an array of values, which MEOS names
    ``<type>arr_<writer>`` beside the ``<type>_<writer>`` writing one, so no class prefix
    starts it and #_classify leaves it out, as #_classify_from_base finds the constructors
    it leaves out.

    A writer is a function whose SQL name is ``as<Format>``. `tspatialarr_as_text`, whose
    SQL name is ``asText``, is the member of the class of the elements with that name and
    ``Array`` after it: TSpatial.asTextArray beside TSpatial.asText, as
    `temporal_merge_array` is Temporal.mergeArray beside Temporal.merge, which a binding
    without overloading keeps apart. ``<type>`` is the prefix of a class, or stands for the
    class of the C type of the elements (`temparr_out`, over an array of `Temporal`)."""
    match = _ARRAY_WRITER_RE.fullmatch(fn["name"])
    arrays = (fn.get("shape") or {}).get("inputArrays") or []
    sql = fn.get("sqlfn") or ""
    if match is None or not arrays or not re.match("as[A-Z]", sql):
        return None
    cls = next((tgt["class"] for pref, tgt in candidates if pref == match[1]), None)
    if cls is None:
        cls = _pointee(arrays[0]["element"]["c"])
    if cls not in classes:
        return None
    entry = {
        "function": fn["name"],
        "role": "output",
        "scope": "array",
        "backing": fn["name"],
        "ooName": sql + "Array",
    }
    if fn.get("api") != "public":
        entry["ooExclude"] = True
    return cls, entry


def _sql_return_class(fn: dict, sql_classes: dict, parents: dict) -> str | None:
    """The nearest class common to the types the SQL signatures of a function
    answer, as #_sql_receiver_class reads the receiver: ``int_to_set`` answers a
    ``Set *`` in C and an ``intset`` in SQL, so it builds an IntSet."""
    found = set()
    for sig in fn.get("sqlSignatures") or []:
        ret = re.sub(r"\s*\(.*\)$", "", (sig.get("ret") or "").strip())
        cls = sql_classes.get(ret)
        if cls is None:
            return None
        found.add(cls)
    return _nearest_common(found, parents) if found else None


def _sql_named_operators(classes: dict, by_name: dict, parents: dict) -> int:
    """Name an operator after its SQL function where the name of its operation
    is another operation on its class, and answer how many it renamed.

    An operator is named after the leading verb of its C name (#_operator_entry),
    so ``contains_tjsonb_jsonb`` is ``contains``, the name ``contains_temporal_temporal``
    gives every temporal class. Where a method of its own class, an operator SQL
    names after that class (``jsonbContains`` of ``Jsonb``, read by
    #_class_operation), or an ancestor's members, of that name answer another type
    than the operator does (a ``bool`` beside a ``Temporal *``), the two are
    different operations, which no dispatcher of one name can answer both of, and SQL
    already tells them apart by name: ``@>`` on two temporal JSONB values is
    ``tjsonbContains``, the containment of their values, and
    ``#@>`` is ``spanContains``, that of their times. The operator then takes
    the name of its SQL function (``sqlfn``), as the owner ruled on 2026-11-10;
    an operator answering the type its ancestor's members answer
    (``tboxContains`` beside ``spanContains``) is the same operation on another
    class and keeps the shared name, as #_sql_receiver_class keeps it."""

    def ret(fn):
        return " ".join(
            (((by_name.get(fn) or {}).get("returnType") or {}).get("c") or "").replace("const ", "").split()
        )

    named, methods, own = {}, {}, {}
    for cls, spec in classes.items():
        for m in spec.get("methods", []) + spec.get("operators", []):
            if not m.get("ooExclude"):
                named.setdefault((cls, m["ooName"]), []).append(m["function"])
        for m in spec.get("methods", []):
            if not m.get("ooExclude"):
                methods.setdefault((cls, m["ooName"]), []).append(m["function"])
        for o in spec.get("operators", []):
            sql = (by_name.get(o["function"]) or {}).get("sqlfn") or ""
            if not o.get("ooExclude") and _class_operation(sql, {cls.lower()}):
                own.setdefault((cls, o["ooName"]), []).append(o["function"])
    n = 0
    for cls, spec in classes.items():
        for entry in spec.get("operators", []):
            taken = methods.get((cls, entry["ooName"]), []) + [
                f for a in _ancestors_of(cls, parents) for f in named.get((a, entry["ooName"]), [])
            ]
            if not any(
                held and ret(entry["function"]) not in {ret(f) for f in held}
                for held in (taken, own.get((cls, entry["ooName"])))
            ):
                continue
            sql = (by_name.get(entry["function"]) or {}).get("sqlfn")
            if not sql:
                continue
            entry["ooName"] = sql
            n += 1
    return n


def _sql_operator(fn: dict | None, args: tuple[str, str] | None = None) -> dict | None:
    """The ``operator`` (#attach_operators of parser/indexsearch.py) of a function's two-argument
    SQL signature, over ``args`` when given, or ``None``."""
    for sig in (fn or {}).get("sqlSignatures") or []:
        a = sig.get("args") or []
        if sig.get("operator") and len(a) == 2 and (args is None or (str(a[0]).lower(), str(a[1]).lower()) == args):
            return sig["operator"]
    return None


def _sql_named_methods(classes: dict, by_name: dict, parents: dict) -> int:
    """Name a method after its SQL function where the name of its operation is
    another operation of an ancestor, and answer how many it renamed.

    A method is named after the rest of its C name, so ``tjsonb_insert`` is
    ``insert``, the name ``temporal_insert`` gives every temporal class. The two are
    different operations: SQL names one after the class, ``tjsonbInsert``, which
    inserts a JSONB value into every value of a temporal one, and the other by the
    operation alone, ``insert``, which inserts the instants of a temporal value
    into another. A subclass redefining ``insert`` hides the inherited one, and a
    language checking an override refuses it. The method then takes the name of its
    SQL function (``sqlfn``), the name #_sql_named_operators gives an operator in
    the same place. Where the member of the ancestor has a SQL function named after
    a class too, the two are one operation on two classes and share the name."""
    operations = {}
    for cls, spec in classes.items():
        for m in spec.get("methods", []) + spec.get("operators", []):
            if not m.get("ooExclude"):
                sql = (by_name.get(m["function"]) or {}).get("sqlfn")
                operations.setdefault((cls, m["ooName"]), set()).add(sql)
    n = 0
    for cls, spec in classes.items():
        for entry in spec.get("methods", []):
            sql = (by_name.get(entry["function"]) or {}).get("sqlfn") or ""
            op = _class_operation(sql, {cls.lower()})
            name = entry["ooName"]
            if entry.get("ooExclude") or op is None or name != op[0].lower() + op[1:]:
                continue
            if any(name in operations.get((a, name), ()) for a in _ancestors_of(cls, parents)):
                entry["ooName"] = sql
                n += 1
    return n


def _reflected_by_commutator(classes: dict, by_name: dict) -> dict[str, int]:
    """Name each reflected member (``receiver: right``, the operation onto the right operand)
    by the commutator its SQL operator declares (#_sql_operator), and answer how many took each
    form. The owner's rule: no member carries an ``r`` of its own.

    - COMMUTATIVE, the operator its own commutator (``&`` of ``tAnd``): ``b & tb`` is
      ``tb & b``, so the forward member answers it and the member is excluded.
    - A CONVERSE, another operator (``<<`` against ``>>``): ``x << s`` is ``s >> x``; where the
      class's forward member of the converse takes the same operand, it answers it and the member
      is excluded, else the member is static as below.
    - NO COMMUTATOR (``-``, ``/``, ``&<``), or no operator at all: the member is STATIC, named as
      the forward member, its parameters the operands in SQL order (``TFloat.sub(5.0, tf)`` is
      ``tSub(5.0, tf)``): ``receiver: none``.
    """
    counts = {"commutative": 0, "converse": 0, "static": 0}
    # A member of a generic class (Set.contained over contained_value_set) has no SQL
    # signature of its own: it takes the operator its SQL name has over the leaf types,
    # when every signature of that name states the same one.
    by_sqlfn: dict[str, set] = {}
    for f in by_name.values():
        op = _sql_operator(f)
        if op and f.get("sqlfn"):
            by_sqlfn.setdefault(f["sqlfn"], set()).add((op["symbol"], op.get("commutator")))

    def operator_of(fn: dict | None) -> dict | None:
        op = _sql_operator(fn)
        if op or not fn:
            return op
        ops = by_sqlfn.get(fn.get("sqlfn") or "", set())
        if len(ops) == 1:
            symbol, commutator = next(iter(ops))
            return {"symbol": symbol, "commutator": commutator}
        return None

    for spec in classes.values():
        ops = spec.get("operators", [])
        forward = {}
        for e in ops:
            if e.get("receiver") == "left":
                op = operator_of(by_name.get(e.get("function")))
                if op:
                    forward.setdefault(op["symbol"], []).append(e)
        for e in ops:
            name = e.get("ooName") or ""
            if e.get("receiver") != "right" or not (len(name) > 1 and name[0] == "r" and name[1].isupper()):
                continue
            fwd_name = name[1].lower() + name[2:]
            op = operator_of(by_name.get(e.get("function")))
            commutator = op and op.get("commutator")
            if commutator and commutator == op["symbol"]:
                e["ooExclude"] = True
                e["ooExcludeReason"] = f"commutative: {fwd_name} answers it"
                counts["commutative"] += 1
                continue
            if commutator and any(c.get("other") == e.get("other") for c in forward.get(commutator, [])):
                conv = next(c for c in forward[commutator] if c.get("other") == e.get("other"))
                e["ooExclude"] = True
                e["ooExcludeReason"] = f"converse: {conv['ooName']} answers it"
                counts["converse"] += 1
                continue
            e["ooName"] = fwd_name
            e["receiver"] = "none"
            counts["static"] += 1
    return counts


def _sql_named_lifted_operations(classes: dict, by_name: dict) -> int:
    """Name each operator whose SQL function is a temporal, ever or always operation after
    that function, and answer how many it renamed.

    Chapter 18 names such an operation by a prefix and the operation in words: ``t`` the
    temporal answer at each instant (``tEqual``, ``tLessThan``, ``tSub``), ``e`` whether it
    ever holds (``eEqual``, ``eLessThan``), ``a`` whether it always holds (``aEqual``). The
    operator is named after the leading verb of its C name (#_operator_entry), ``teq``,
    ``everLt``, ``alwaysEq``, ``sub``, whose letters are not those of the SQL name, so
    #_sql_spelled_oonames cannot respell it. An operator whose SQL function (``sqlfn``) is
    one letter of ``t``, ``e`` or ``a`` followed by a capital takes that name; a reflected
    operator (``receiver: right``) takes it after its ``r`` (``rTEqual``), as
    #_reflected_by_commutator reads it."""
    n = 0
    for spec in classes.values():
        for entry in spec.get("operators", []):
            sql = (by_name.get(entry.get("function")) or {}).get("sqlfn") or ""
            if not re.fullmatch(r"[tea][A-Z][A-Za-z0-9]*", sql):
                continue
            name = entry.get("ooName") or ""
            reflected = entry.get("receiver") == "right" and len(name) > 1 and name[0] == "r" and name[1].isupper()
            new = "r" + sql[0].upper() + sql[1:] if reflected else sql
            if new != name:
                entry["ooName"] = new
                n += 1
    return n


def _sql_named_class_operations(classes: dict, by_name: dict) -> int:
    """Name each operator whose SQL function is a class name and an operation after that
    operation, and answer how many it renamed.

    Chapter 18 names an operation of one type by the type's name and the operation in
    words (``setUnion``, ``spanContains``, ``tboxLeft``), and the member of that class
    drops the type's name, which its receiver supplies: ``union``, ``contains``,
    ``left``, the name #_operator_entry gives most of them from their C verb. Where the C
    verb has other letters (``textcat_text_textset`` is ``setConcat``,
    ``contains_tjsonb_jsonb`` is ``tjsonbContains``), the operator takes the operation of
    its SQL name, as #_sql_named_lifted_operations names a lifted one: an operator whose
    SQL function (``sqlfn``) is a class name in lower case followed by a capital takes the
    rest, its first letter in lower case; a reflected one takes it after its ``r``. Two
    names stay: one #_sql_named_operators gave as the whole SQL name, since a method of
    the class answers another kind of value under the operation alone
    (``tjsonbContains`` beside ``Jsonb.contains``), and one another operator of the class
    with the same other operand already holds (``inter_tbox_tbox`` beside
    ``intersection_tbox_tbox``), so no two members become one."""
    prefixes = {c.lower() for c in classes}
    n = 0
    for spec in classes.values():
        ops = spec.get("operators", [])
        for entry in ops:
            sql = (by_name.get(entry.get("function")) or {}).get("sqlfn") or ""
            op = _class_operation(sql, prefixes)
            if op is None:
                continue
            name = entry.get("ooName") or ""
            reflected = entry.get("receiver") == "right" and len(name) > 1 and name[0] == "r" and name[1].isupper()
            if name in (sql, "r" + sql[0].upper() + sql[1:]):
                continue
            new = "r" + op if reflected else op[0].lower() + op[1:]
            if new == name or any(
                o is not entry
                and o.get("ooName") == new
                and o.get("other") == entry.get("other")
                and o.get("receiver") == entry.get("receiver")
                for o in ops
            ):
                continue
            entry["ooName"] = new
            n += 1
    return n


def _sql_named_restrictions(classes: dict, by_name: dict) -> int:
    """Name each restriction after the SQL function its function deploys, and answer
    how many it renamed.

    Chapter 18 names each operation once, and a method takes that name, which each
    binding re-cases in its own convention, as #_sql_named_lifted_operations names
    the temporal, ever and always operators: ``tgeo_at_geom`` is
    ``TGeo.atGeometry`` (``at_geometry`` in Python), not the ``atGeom`` its C name
    gives, ``tpose_at_pose`` is ``TPose.atValue`` and
    ``tfloat_value_at_timestamptz`` is ``TFloat.valueAtTimestamp``. A restriction
    (``role: restriction``) of the public API takes the SQL name its function
    deploys, the ``sqlName`` of its SQL signatures, else its ``sqlfn``, where that
    is one name without an underscore; a function serving several is none of
    them. Two restrictions keep the name they have: one whose SQL name several
    restrictions of its class take (``temporal_at_tstzset`` and
    ``temporal_at_tstzspan`` both deploy ``atTime``), since a binding with no
    overloading by argument type tells them apart by name, and one whose SQL name
    another member of its class holds, so no two members become one, as
    #_sql_named_class_operations keeps one. A function of the internal API keeps
    its name, a variant over Datums of the public function the SQL name belongs
    to (``temporal_value_at_timestamptz`` beside ``tfloat_value_at_timestamptz``)."""
    by_class = {}
    for cls, spec in classes.items():
        named = by_class[cls] = {}
        for entry in spec.get("methods", []):
            fn = by_name.get(entry.get("function")) or {}
            if entry.get("role") != "restriction" or fn.get("api") != "public":
                continue
            sigs = fn.get("sqlSignatures") or []
            names = {s.get("sqlName") or fn.get("sqlfn") for s in sigs} if sigs else {fn.get("sqlfn")}
            sql = names.pop() if len(names) == 1 else None
            if sql and "_" not in sql:
                named.setdefault(sql, []).append(entry)
    n = 0
    for cls, named in by_class.items():
        spec = classes[cls]
        held = {e.get("ooName") for e in spec.get("methods", []) + spec.get("operators", [])}
        for sql, entries in named.items():
            entry = entries[0]
            if len(entries) != 1 or entry.get("ooName") == sql or sql in held:
                continue
            held.discard(entry.get("ooName"))
            held.add(sql)
            entry["ooName"] = sql
            n += 1
    return n


def _class_operation(sql: str, prefixes: set) -> str | None:
    """The operation a SQL function name states after a class name, as
    #_sql_named_class_operations reads it: ``spanLeft`` is ``Left`` and
    ``spansetBefore`` is ``Before``, where ``prefixes`` holds the class names in
    lower case; None for a SQL name that does not start with one followed by a
    capital."""
    m = re.fullmatch(r"([a-z0-9]+)([A-Z][A-Za-z0-9]*)", sql)
    return m.group(2) if m and m.group(1) in prefixes else None


def _sql_named_instantiations(classes: dict, by_name: dict, sql_classes: dict) -> int:
    """Name each operand pair of a forward operator whose SQL signatures call it by
    another class operation than the operator's, and answer how many pairs it named.

    One C function can serve two SQL names: ``left_span_span`` is ``spanLeft``
    over the number spans and ``spanBefore`` over ``datespan`` and ``tstzspan``,
    as the position of a time value is before or after another, not left or right
    of it. The operator takes the name of its ``sqlfn`` (``left``), which is not
    the member a TsTzSpan has. The pair a signature instantiates
    (#_sql_instantiations) takes the operation of that signature's SQL name
    (``sqlName``, else the function's ``sqlfn``), read as
    #_sql_named_class_operations reads it, where it differs from the operator's:
    ``{receiverClass: TsTzSpan, otherClass: TsTzSpan, ooName: before}``. A pair
    whose name is the operator's states none. Only an operator named by that same
    rule names its pairs, and only a forward one (``receiver: left``): a reflected
    operator is named by its commutator (#_reflected_by_commutator). A pair its
    signatures call by several operations (``eIntersects`` and ``aIntersects``
    over one pair, told apart by a bound argument) is not named either. An
    operator whose signatures name one pair, which #_sql_instantiations leaves
    unstated, states it here when the pair is named."""
    prefixes = {c.lower() for c in classes}

    def member(sql):
        op = _class_operation(sql or "", prefixes)
        return op[0].lower() + op[1:] if op else None

    n = 0
    for spec in classes.values():
        for entry in spec.get("operators", []):
            fn = by_name.get(entry.get("function")) or {}
            if entry.get("receiver") != "left" or entry.get("ooName") != member(fn.get("sqlfn")):
                continue
            receivers = _sql_classes_by_signature(fn, 0, sql_classes)
            others = _sql_classes_by_signature(fn, 1, sql_classes)
            if receivers is None or others is None:
                continue
            names: dict[tuple, set] = {}
            for sig, pair in zip(fn.get("sqlSignatures") or [], zip(receivers, others, strict=False), strict=False):
                names.setdefault(pair, set()).add(member(sig.get("sqlName") or fn["sqlfn"]))
            named = {
                p: next(iter(s)) for p, s in names.items() if len(s) == 1 and None not in s and s != {entry["ooName"]}
            }
            if not named:
                continue
            pairs = []
            for r, o in sorted(names):
                pair = {"receiverClass": r, "otherClass": o}
                if (r, o) in named:
                    pair["ooName"] = named[(r, o)]
                pairs.append(pair)
            entry["instantiations"] = pairs
            n += len(named)
    return n


def _sql_spelled_oonames(classes: dict, by_name: dict) -> int:
    """Spell each member's name with the word boundaries of its SQL function,
    and answer how many it respelled.

    A member is named from its C name (#_ooname), whose words are split by its
    underscores alone, so a C name that writes two words as one gives them as
    one: ``stbox_hasx`` is ``hasx``, ``eintersects_tgeo_geo`` is ``eintersects``.
    The SQL function of the same operation (``sqlfn``) writes those words
    apart, ``hasX`` and ``eIntersects``, as chapter 18 documents them. Where the
    member's name is, letter for letter and ignoring case, the end of its SQL
    function's name, the member takes that end as the SQL name spells it; a
    first word of capitals (``NDims``, ``SRID``) keeps them, any other starts in
    lower case. A name the SQL function does not end with (a prefixed portable
    name over other words) keeps the name #_ooname gives it.

    A SQL type named in a member keeps its letters as #_ooname spells them: the
    type is one word in a member's name, as its SQL type name is spelled
    (``toH3indexSet``, ``toSpanset``), though the SQL function writes its class
    name (``geoToH3IndexSet``). A type token is a word of the member's name as
    #_ooname writes it that is also a word of the C name between underscores
    and a SQL type the functions' SQL signatures name: the ``h3index`` of
    ``toH3indexSet`` is one, the ``tint`` of ``tintersects`` and the ``pose`` of
    ``asGeopose`` are none."""
    types = {
        t.lower()
        for f in by_name.values()
        for s in f.get("sqlSignatures") or []
        for t in list(s.get("args") or []) + [s.get("ret")]
        if isinstance(t, str) and len(t) > 3 and t.isalnum()
    }
    n = 0
    for spec in classes.values():
        for entry in spec.get("methods", []) + spec.get("operators", []):
            name = entry.get("ooName")
            sql = (by_name.get(entry.get("function")) or {}).get("sqlfn")
            # A reflected member is r and its operation (#_operator_entry): the operation
            # is spelled as the forward member is, then follows the r as a word.
            reflected = (
                entry.get("receiver") == "right" and name and len(name) > 1 and name[0] == "r" and name[1].isupper()
            )
            if reflected:
                name = name[1].lower() + name[2:]
            if not name or not sql or len(sql) < len(name):
                continue
            tail = sql[len(sql) - len(name) :]
            if tail.lower() != name.lower() or tail == name:
                continue
            if not (len(tail) > 1 and tail[1].isupper()):
                tail = tail[0].lower() + tail[1:]
            parts = types & set(entry.get("function", "").split("_"))
            for word in re.finditer(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name):
                if word.group().lower() in parts:
                    i, j = word.span()
                    tail = tail[:i] + name[i:j] + tail[j:]
            if reflected:
                tail, name = "r" + tail[0].upper() + tail[1:], "r" + name[0].upper() + name[1:]
            if tail != name:
                entry["ooName"] = tail
                n += 1
    return n


def _is_plumbing(fn: dict) -> bool:
    """Whether a function is no operation a user calls: one that is not public, one SQL
    does not name, and a step of an aggregate, which SQL reaches through the aggregate."""
    steps = (*_OONAME_EXCLUDE_SUFFIXES, "_serialize", "_deserialize")
    return fn.get("api") != "public" or not fn.get("sqlfn") or fn["name"].endswith(steps)


def _covering_classes(found: set, parents: dict) -> list:
    """The fewest classes holding exactly the classes ``found``: a class stands for the
    ones below it where every one of them is there. ``geometry`` and ``geography`` are all
    the classes below Geo, so a function of both is a member of Geo, while ``tpcpoint`` and
    ``tpcpatch`` are two of the many below TSpatial, which would offer it on a
    TGeomPoint that it refuses."""
    below: dict[str, set] = {}
    for cls, parent in parents.items():
        below.setdefault(parent, set()).add(cls)
    held = set(found)
    while True:
        whole = {p for p, children in below.items() if p and p not in held and children <= held}
        if not whole:
            return sorted(c for c in held if parents.get(c) not in held)
        held |= whole


def _classify_by_first_argument(fn: dict, sql_classes: dict, parents: dict, ctypes: dict, byvalue: frozenset) -> list:
    """The classes and entries of a function the other rules leave without a class, read
    from the first argument of its SQL signatures: ``h3GridRing(h3index, integer)`` is
    H3Index.h3GridRing. The decision of the owner of 2027-01-02.

    The first SQL argument must be the first C parameter, and that parameter a value of
    the class: ``srsSRID(text)`` takes a ``char *``, which no class is. A function whose
    signatures name several classes is a member of each (#_covering_classes), with the
    other operand read from the signatures of that class, so ``tpcpoint -|- tpcpoint``
    and ``tpcpatch -|- tpcpatch`` are two members though one C function answers both.

    A member is named as SQL names it. An operator of two operands, which MEOS names
    ``<op>_<left>_<right>``, is an operator entry as #_classify_operator builds one."""
    if _is_plumbing(fn):
        return []
    named = _sql_classes_by_signature(fn, 0, sql_classes)
    if not named:
        return []
    sigs, first = fn["sqlSignatures"], fn["params"][0]
    for cls in named:
        if cls in byvalue:
            if "*" in first.get("cType", ""):
                return []
        elif not _operator_receiver(first, cls, ctypes):
            return []
    parts = fn["name"].split("_")
    operator = len(fn["params"]) == 2 and len(parts) > 2 and any(s.get("operator") for s in sigs)
    others = _sql_classes_by_signature(fn, 1, sql_classes) if operator else None
    out = []
    for cls in _covering_classes(set(named), parents):
        if operator:
            entry = _operator_entry(fn, "_".join(parts[:-2]), "left", parts[-1])
            taken = {o for c, o in zip(named, others or [], strict=False) if cls in (c, *_ancestors_of(c, parents))}
            other = _nearest_common(taken, parents) if taken else None
            if other:
                entry["otherClass"] = other
        else:
            entry = {
                "function": fn["name"],
                "role": _role(fn["name"]),
                "scope": "firstArgument",
                "backing": fn["name"],
                "ooName": fn["sqlfn"],
            }
        out.append((cls, entry))
    return out


def _module_functions(fns: list, parents: dict, sql_classes: dict) -> list:
    """The functions no class holds and a user calls, each a function of the module under
    its SQL name: ``meosVersion()``, ``round(float, integer)`` and ``minDistance`` of two
    arrays, whose first argument is no value of a class. The decision of the owner of
    2027-01-02.

    SQL tells the functions of one name apart by their types. A binding without
    overloading reads ``ooName``, which is one function's alone: where several share the
    SQL name, one over an array adds the class of its elements and ``Array``
    (``roundPoseArray`` beside ``round``), as #_classify_array_writer writes
    ``asTextArray``, and one whose C name ends its verb with what tells it apart adds that
    ending (``makePoint2d`` of `geompoint_make2d`, ``makePoint3d`` of `geompoint_make3d`)."""
    entries = [
        {"function": fn["name"], "role": "function", "scope": "module", "backing": fn["name"], "ooName": fn["sqlfn"]}
        for fn in fns
    ]
    names = [e["ooName"] for e in entries]
    for fn, entry in zip(fns, entries, strict=True):
        if names.count(fn["sqlfn"]) < 2:
            continue
        firsts = [(s.get("args") or [""])[0].strip() for s in fn.get("sqlSignatures") or []]
        elements = {sql_classes.get(a.removesuffix("[]")) for a in firsts if a.endswith("[]")}
        common = _nearest_common(elements, parents) if elements and None not in elements else None
        verb = re.match(r"[a-z]+", fn["sqlfn"])
        ending = re.search(rf"_{verb[0]}([a-z0-9]+)$", fn["name"]) if verb else None
        if common:
            entry["ooName"] += common + "Array"
        elif ending:
            entry["ooName"] += ending[1]
    names = [e["ooName"] for e in entries]
    shared = sorted({n for n in names if names.count(n) > 1})
    if shared:
        raise ValueError(f"functions of the module sharing a name: {', '.join(shared)}")
    return entries


def _operator_entry(fn: dict, op: str, receiver: str, other: str) -> dict:
    """One operator of a class: the method the receiver-typed rule names."""
    entry = {
        "function": fn["name"],
        "role": "operator",
        "scope": "operator",
        "backing": fn["name"],
        "ooName": _camel(op),
        "receiver": receiver,
    }
    if other:
        entry["other"] = other
    if fn.get("api") != "public":
        entry["ooExclude"] = True
    return entry


def _role(fn_name: str) -> str:
    n = fn_name
    if (
        n.endswith("_make")
        or "_from_base" in n
        or "_from_mfjson" in n
        or n.endswith("_in")
        or n.endswith("_from_wkb")
        or n.endswith("_from_hexwkb")
        or n.endswith("_copy")
    ):
        return "constructor"
    if (
        n.endswith("_out")
        or "_as_text" in n
        or "_as_wkb" in n
        or "_as_hexwkb" in n
        or "_as_mfjson" in n
        or "_as_ewkt" in n
    ):
        return "output"
    if "_to_" in n or n.endswith("_to_tbox") or n.endswith("_to_stbox"):
        return "conversion"
    if "_at_" in n or "_minus_" in n or n.endswith("_at_value") or n.endswith("_minus_value"):
        return "restriction"
    for agg in ("_tagg", "_extent_transfn", "_transfn", "_finalfn", "_combinefn", "_tcount"):
        if agg in n:
            return "aggregate"
    if any(
        n.endswith(c)
        for c in (
            "_eq",
            "_ne",
            "_lt",
            "_le",
            "_gt",
            "_ge",
            "_cmp",
            "_overlaps",
            "_contains",
            "_intersects",
            "_eq_temporal",
        )
    ):
        return "predicate"
    return "accessor"


# Each acronym token spelled as the SQL names of MobilityDB spell it
# (``asHexWKB``, ``asHexEWKB``, ``asEWKB``, ``asEWKT``, ``asMFJSON``,
# ``asGeoJSON``, ``asMVTGeom``, ``setSRID``), so a binding's case transform
# renders it as the portable name does (Go ``AsHexWKB``, JS ``asHexWKB``); the
# tokens no SQL name carries are upper-case, as PostGIS's ``ST_AsGML``.
_ACRONYMS = {
    "wkb": "WKB",
    "ewkb": "EWKB",
    "hexwkb": "HexWKB",
    "hexewkb": "HexEWKB",
    "wkt": "WKT",
    "ewkt": "EWKT",
    "mfjson": "MFJSON",
    "mvt": "MVT",
    "mvtgeom": "MVTGeom",
    "geojson": "GeoJSON",
    "gml": "GML",
    "kml": "KML",
    "srid": "SRID",
    "srs": "SRS",
    "json": "JSON",
    "sql": "SQL",
}

# The error every binding raises for a MEOS error code: one base and, under it,
# one error per code but `MEOS_SUCCESS`, named `Meos` + the code's words +
# `Exception`, the code read without `MEOS_ERR_` or `MEOS_`, each word
# capitalized and the acronyms spelled as #_ACRONYMS states
# (`MEOS_ERR_MFJSON_INPUT`: `MeosMFJSONInputException`). The catalog states each
# name, so a binding declares it and derives none.
ERROR_BASE = "MeosException"


def exception_name(code: str) -> str:
    """The name of the error a binding raises for the MEOS error code `code`."""
    words = re.sub(r"^MEOS_(ERR_)?", "", code).lower().split("_")
    return "Meos" + "".join(_ACRONYMS.get(w, w[:1].upper() + w[1:]) for w in words) + "Exception"


# Generic superclass / companion tokens a method may carry when its scope is
# not the leaf class itself (``temporal_*`` on a concrete type, ``set_*`` on a
# collection). Tried after the class's own token, longest first.
_GENERIC_TOKENS = ("temporal", "tnumber", "tspatial", "tgeo", "tpoint", "spanset", "span", "set", "box")

# The token MEOS gives a geometry operand where the operation takes a point
# (``bearing_point_tpoint``); #_classify_operator reads it as the ``geo``
# token, beside the tokens of #_GENERIC_TOKENS.
_POINT_TOKEN = "point"

# Internal machinery that is classified to a class but is not a user-facing
# method: SQL aggregate transition/final/combine functions.
_OONAME_EXCLUDE_SUFFIXES = ("_transfn", "_finalfn", "_combinefn")

# Editorial name fixes for the rare cases mechanical derivation gets wrong.
# Deliberately minimal — the clean derived name is canonical, so legacy
# binding spellings are not carried forward. What belongs here is a function the
# derivation cannot name at all: one whose whole name IS its class's prefix, so
# dropping the prefix leaves nothing, or one whose derived name another
# function of its class holds.
_OONAME_OVERRIDES: dict[str, str] = {
    # `meos_pc_schema(pcid)` answers the schema the cache holds for a pcid.
    "meos_pc_schema": "get",
    # `create` is `meos_array_create` in the same class, and a binding whose
    # language has no overloading holds one member of a name.
    "index_result_create": "createIndexResult",
}

# The binary writer and reader of a type, `<type>_as_wkb` and
# `<type>_from_wkb`, carry the names chapter 18 of the manual gives the send
# and receive functions of every type, `asBinary` and `<type>FromBinary`, as
# #_ACRONYMS spells the other formats as their SQL names do (`asHexWKB`,
# `asEWKB`). The member is read once the class token is stripped
# (#_strip_class_token), so `temporal_as_wkb` and `set_from_wkb` are both
# named here.
_FORMAT_MEMBERS: dict[str, str] = {"as_wkb": "asBinary", "from_wkb": "fromBinary"}


def _strip_class_token(fn_name: str, cls: str, prefix: str = "") -> str:
    """Drop the class prefix the function-name object model encodes, leaving
    the bare member name. Tries the prefix the classifier matched and the
    class's own lower-cased token, then the generic superclass tokens, longest
    match wins.

    The matched prefix is what a class whose C prefix is not its lower-cased
    name is reached by — `geom_*` for Geometry, `geog_*` for Geography — and
    without it those members keep the prefix twice over, as `geomBuffer` on a
    Geometry."""
    tokens = sorted({cls.lower(), prefix, *_GENERIC_TOKENS} - {""}, key=len, reverse=True)
    for tok in tokens:
        if fn_name == tok:
            return ""
        if fn_name.startswith(tok + "_"):
            return fn_name[len(tok) + 1 :]
    return fn_name


def _camel(member: str) -> str:
    """camelCase a snake member name, each acronym token spelled as `_ACRONYMS` states."""
    parts = [p for p in member.split("_") if p]
    out = []
    for i, p in enumerate(parts):
        if p in _ACRONYMS:
            out.append(_ACRONYMS[p])
        elif i == 0:
            out.append(p)
        else:
            out.append(p[:1].upper() + p[1:])
    return "".join(out)


def _ooname(fn_name: str, cls: str, prefix: str = "") -> str:
    """Canonical camelCase OO method name for a classified function."""
    if fn_name in _OONAME_OVERRIDES:
        return _OONAME_OVERRIDES[fn_name]
    member = _strip_class_token(fn_name, cls, prefix)
    return _FORMAT_MEMBERS.get(member) or _camel(member)


def _oo_excluded(fn: dict, role: str) -> bool:
    """True for functions classified to a class that are internal machinery,
    not user OO methods: functions the catalog marks internal (the ``_p`` peeks,
    the bbox / skiplist plumbing, ``*_in`` / ``*_out``), aggregate transition
    helpers, and comparators with no SQL function (qsort / bound / min / max sort
    helpers).

    The internal-API check is the load-bearing one for a binding that generates
    its object layer from ``classes[*].methods``: without it that list mixes the
    public surface with functions a binding cannot call, so every binding would
    re-derive the split. The catalog carries ``api`` per function, so the method
    carries the exclusion and a binding keeps only ``not m['ooExclude']``."""
    name = fn["name"]
    if fn.get("api") != "public":
        return True
    if any(name.endswith(s) for s in _OONAME_EXCLUDE_SUFFIXES):
        return True
    return role == "predicate" and not fn.get("sqlfn")


def _scan_errors(src_root: Path, public: set) -> dict:
    """Static scan: function → set of errorCode it can raise.

    Best-effort, brace-depth based. Builds an ``ensure_* → codes`` map and
    resolves one indirection level (MEOS guards args through ensure_*
    helpers that themselves call meos_error). Every entry is tagged
    via="direct"|"ensure"; nothing is asserted that is not textually
    present in the source.
    """
    raw: dict[str, dict[str, set]] = {}  # fn -> {direct:set, ens:set}
    for cf in sorted(src_root.glob("**/*.c")):
        try:
            lines = cf.read_text(errors="ignore").splitlines()
        except OSError:
            continue
        depth = 0
        cur = None
        prev = ""
        for ln in lines:
            if depth == 0 and "{" in ln:
                m = _FUNC_SIG_RE.match(ln) or _FUNC_SIG_RE.match(prev + ln)
                if m:
                    cur = m.group(2)
                    raw.setdefault(cur, {"direct": set(), "ens": set()})
            if cur:
                for c in _MEOS_ERROR_RE.findall(ln):
                    raw[cur]["direct"].add(c)
                for e in _ENSURE_CALL_RE.findall(ln):
                    raw[cur]["ens"].add(e)
            depth += ln.count("{") - ln.count("}")
            if depth <= 0:
                depth = 0
                cur = None
            prev = ln if not ln.strip().endswith((";", "}", "{")) else ""

    ensure_codes = {f: v["direct"] for f, v in raw.items() if f.startswith("ensure_")}
    result = {}
    for fn in sorted(public):
        rec = raw.get(fn)
        if not rec:
            continue
        codes = []
        for c in sorted(rec["direct"]):
            codes.append({"code": c, "via": "direct"})
        seen = {c["code"] for c in codes}
        for e in sorted(rec["ens"]):
            for c in sorted(ensure_codes.get(e, ())):
                if c not in seen:
                    codes.append({"code": c, "via": "ensure", "through": e})
                    seen.add(c)
        if codes:
            result[fn] = codes
    return result


class MembershipUnavailable(RuntimeError):
    """The source states a membership the lattice cannot use.

    Raised where ``meos_catalog.c`` IS readable and disagrees with the model —
    a predicate the model names that MEOS does not declare, a predicate
    admitting nothing, a leaf modelling a type the relation catalog does not
    relate. Each is a real disagreement, never a missing file: an unreachable
    source is reported as ``membership.status`` instead, the way the error
    contract reports one.
    """


_PREDICATE_TEMPTYPE_RE = re.compile(r"\bT_T[A-Z0-9_]+\b")

#: The tdoubleN types exist for temporal aggregation and are not part of the
#: published model, so a predicate admitting them contributes the rest. Their
#: base types are internal for the same reason and `meos_basetype` says so in
#: its own comment.
_INTERNAL_TEMPTYPES = frozenset({"T_TDOUBLE2", "T_TDOUBLE3", "T_TDOUBLE4"})
_INTERNAL_BASETYPES = frozenset({"T_DOUBLE2", "T_DOUBLE3", "T_DOUBLE4"})


def _predicate_body(cat_src: str, name: str) -> str:
    """The body of the ``name(MeosType ...)`` membership predicate."""
    # The parameter may carry an attribute macro, as `tcellindex_type(MeosType
    # type UNUSED)` does when no cell family is compiled in.
    m = re.search(r"\n" + re.escape(name) + r"\(" + MEOSTYPE_PARAM + r" \w+(?:\s+[A-Z_]+)?\)\s*", cat_src)
    if not m:
        raise MembershipUnavailable(
            f"meos/src/temporal declares no `{name}` predicate — the lattice "
            "names a membership oracle MEOS does not have"
        )
    i = cat_src.index("{", m.end())
    depth, j = 0, i
    while j < len(cat_src):
        depth += (cat_src[j] == "{") - (cat_src[j] == "}")
        if depth == 0:
            return cat_src[i : j + 1]
        j += 1
    return cat_src[i:]


_PREDICATE_TYPE_RE = re.compile(r"\bT_[A-Z0-9_]+\b")


def predicate_types(cat_src: str, name: str) -> list:
    """Every MeosType a membership predicate admits, in MeosType order."""
    seen, out = set(), []
    for t in _PREDICATE_TYPE_RE.findall(_predicate_body(cat_src, name)):
        if t not in _INTERNAL_TEMPTYPES and t not in seen:
            seen.add(t)
            out.append(t)
    if not out:
        raise MembershipUnavailable(f"`{name}` admits no type")
    return out


def byreference_basetypes(cat_src: str) -> list:
    """The base types whose values cross the MEOS boundary as a pointer.

    `basetype_byvalue` names the ones a Datum carries whole; every other base
    type is reached through a pointer, so a method taking or answering one
    needs a class for it. Both predicates are MEOS's to state, which is why
    this reads them instead of listing the answer.
    """
    byvalue = set(predicate_types(cat_src, "basetype_byvalue"))
    return [t for t in predicate_types(cat_src, "meos_basetype") if t not in byvalue and t not in _INTERNAL_BASETYPES]


def predicate_temptypes(cat_src: str, name: str) -> list:
    """The temporal types a membership predicate admits, in MeosType order."""
    seen, out = set(), []
    for t in _PREDICATE_TEMPTYPE_RE.findall(_predicate_body(cat_src, name)):
        if t not in _INTERNAL_TEMPTYPES and t not in seen:
            seen.add(t)
            out.append(t)
    if not out:
        raise MembershipUnavailable(f"`{name}` admits no temporal type")
    return out


def release_nodes(nodes: dict, cat_src: str) -> dict:
    """The nodes of the model the release line of ``cat_src`` has.

    The model names every type MEOS has on master; a release line older than a type
    (stable-1.3 has no tjsonb or tbigint) does not list it in ``MEOS_TYPE_NAMES``, so the
    leaf modelling it is not a class of that line. A leaf whose type the line lists but
    does not relate is a disagreement, which #derive_membership raises; a catalog whose
    type names do not parse keeps every node, so that the derivation reports it.
    """
    named = type_names(cat_src)
    if not named:
        return nodes
    return {
        k: v for k, v in nodes.items() if v.get("kind") != "leaf" or all(t in named for t in v.get("temptypes") or ())
    }


def check_class_names(model: dict, cat_src: str) -> None:
    """Every class of a MEOS type is named as ``MEOS_TYPE_NAMES`` names it.

    The catalog holds the CamelCase name of each type beside its name (#type_camel_names),
    the one table the bindings name their classes from, so a leaf of the model naming its
    type otherwise is a disagreement, raised rather than published. A catalog whose rows
    hold the name alone (stable-1.3) names no class, and nothing is compared.
    """
    camel = type_camel_names(cat_src)
    if not camel:
        return
    wrong = []
    for nodes in [model["lattice"]] + [model["companions"][fam]["nodes"] for fam in _companion_families(model)]:
        for name, spec in nodes.items():
            if name.startswith("_") or spec.get("kind") != "leaf":
                continue
            types = list(spec.get("temptypes") or [])
            if isinstance(spec.get("temptype"), str):
                types.append(spec["temptype"])
            wrong += [
                f"{name} models {t}, which MEOS_TYPE_NAMES names {camel[t]}"
                for t in types
                if t in camel and camel[t] != name
            ]
    if wrong:
        raise ValueError("classes the catalog names otherwise: " + "; ".join(wrong))


def check_scope_classes(classes: dict, model: dict) -> None:
    """No class wraps a type the model's ``scope`` lists, as #check_class_names refuses
    a class named otherwise: a type of ``hostTypes`` a binding holds as its language's
    own type and a type of ``outOfBindingScope`` no binding carries, the lists
    #_binding_scope of parser/codecs.py marks on ``typeEncodings`` from
    #_SCOPE_LISTS, so a class wrapping one would hand every binding what the ruling
    keeps out."""
    from parser.codecs import _SCOPE_LISTS

    scope = model.get("scope") or {}
    listed = {t: key for key, _value in _SCOPE_LISTS for t in (scope.get(key) or {}).get("types") or ()}
    wrong = sorted(
        f"{cls} wraps {c['cType']}, which scope.{listed[c['cType']]} lists"
        for cls, c in classes.items()
        if c.get("cType") in listed
    )
    if wrong:
        raise ValueError("classes of types out of the object layer: " + "; ".join(wrong))


def membership_source(catalog: Path) -> str:
    """The text a membership predicate is read from: ``meos_catalog.c`` first,
    then every other source beside it in ``meos/src/temporal``, the directory
    #locate_temporal_source of parser/typerelations.py resolves.  MEOS states a
    category of types where its family lives, as ``tcellindex_type`` of
    ``tcellindex.c`` states the temporal cell indexes, and #predicate_types
    reads the first definition of the name it is given, so the catalog's own
    predicates keep precedence."""
    parts = [catalog.read_text(errors="ignore")]
    for path in sorted(catalog.parent.glob("*.c")):
        if path != catalog:
            parts.append(path.read_text(errors="ignore"))
    return "\n".join(parts)


def derive_membership(nodes: dict, cat_src: str, basetypes: dict) -> None:
    """Fill each node's membership from the catalog, in place.

    A node naming a `predicate` takes the types that predicate admits; a leaf
    takes the base type ``MEOS_RELTYPE_CATALOG`` gives the one type it models.
    Neither is stated in the model file: both are MEOS's to say, and a copy of
    either is a second source that goes stale the next time MEOS gains a type.
    """
    for name, spec in nodes.items():
        pred = spec.get("predicate")
        if pred:
            spec["temptypes"] = predicate_temptypes(cat_src, pred)
        temptypes = spec.get("temptypes")
        if spec.get("kind") == "leaf" and temptypes:
            temptype = temptypes[0]
            if temptype not in basetypes:
                raise MembershipUnavailable(f"{name} models {temptype}, which the relation catalog gives no base type")
            spec["cBaseType"] = basetypes[temptype]


def _class_ctypes(
    classes: dict,
    functions: dict,
    parents: dict,
    subtype_classes: dict,
    byvalue: frozenset = frozenset(),
    named: frozenset = frozenset(),
) -> dict:
    """The C type each class's instances are a pointer to, read through
    #_slot_pointee, or carry by value, read through #_slot_value_type.

    A binding declares every wrapper in terms of it, so leaving it to each
    binding to work out is what makes a class a binding cannot type unless it
    is edited. It is read here from the signatures MEOS already publishes: a
    receiver-role method takes the value it is called on first, so the pointee
    of that parameter names the type, and the class's own methods answer for
    it. A class whose methods build values rather than take them — the
    concrete `<leaf><subtype>` classes hold constructors alone — takes the
    answer of the subtype it is a product of, then what its own methods RETURN,
    and any other class its parent's, which is the same C type by construction.
    A class in ``byvalue`` reads the same evidence through #_slot_value_type,
    as its values cross by value: H3Index is the typedef its methods take.

    A class named as a struct or typedef the catalog states (``named``) is a
    value of that type, whatever its methods take first: the four
    `rtree_nn_cursor_open_<box>` take the tree they walk and answer the
    cursor, so a count of first parameters would make RTreeNNCursor a tree.
    """
    own, made = {}, {}
    for cls, spec in classes.items():
        seen, answered = {}, {}
        carried = _slot_value_type if cls in byvalue else _slot_pointee
        for method in spec["methods"]:
            fn = functions.get(method["function"])
            if not fn:
                continue
            pointee = carried(fn.get("returnType", {}))
            if pointee and pointee not in _NOT_A_CLASS_POINTEE:
                answered[pointee] = answered.get(pointee, 0) + 1
            if method["role"] not in _RECEIVER_ROLES:
                continue
            params = fn.get("params")
            if not params:
                continue
            pointee = carried(params[0])
            if pointee:
                seen[pointee] = seen.get(pointee, 0) + 1
        for source, out in ((seen, own), (answered, made)):
            ranked = sorted(source.items(), key=lambda kv: -kv[1])
            if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
                out[cls] = ranked[0][0]

    resolved: dict = {}

    def resolve(cls, walked=frozenset()):
        if cls in resolved:
            return resolved[cls]
        if cls in named:
            resolved[cls] = cls
        elif cls in subtype_classes:
            # A concrete class is a value of its subtype whatever its own
            # methods take first: trgeometryseqset_make_gaps takes the
            # reference geometry, and its class is a TSequenceSet all the same.
            resolved[cls] = resolve(subtype_classes[cls], walked | {cls})
        elif cls in own:
            resolved[cls] = own[cls]
        elif cls in made:
            # No method takes one, so what the class MAKES says what it is —
            # a type MEOS only ever hands over, never calls a method on, is
            # reached that way and no other.
            resolved[cls] = made[cls]
        else:
            parent = parents.get(cls)
            resolved[cls] = resolve(parent, walked | {cls}) if parent and parent not in walked | {cls} else None
        return resolved[cls]

    return {cls: resolve(cls) for cls in classes}


def _untyped_value(fn: dict) -> bool:
    """Whether the function takes or answers a value C declares as ``void *`` alone
    (`meos_array_add`, `meos_array_get`), read by #_slot_pointee: no type states what
    the pointer is to, so an object layer has no class to take or answer, and the
    function stays in the low-level layer."""
    return "void" in map(_slot_pointee, [fn.get("returnType") or {}, *(fn.get("params") or [])])


def _record_fields(fn: dict, reads: dict) -> list:
    """The fields of the record a function answers, each of the type its out-parameter
    (``reads``) points at, or of the function's own result where the field names no
    out-parameter. The type is the parameter's less one ``*``, so what is written through
    a ``double **`` is the ``double *`` a function answering that array returns."""
    params = {p["name"]: p for p in fn["params"]}
    fields = []
    for field, param in reads.items():
        if param is None:
            result = fn["returnType"]
            typed = {"cType": result["c"], "canonical": result.get("canonical") or result["c"]}
        else:
            ctype, canonical = (
                _QUALIFIER_RE.sub("", params[param].get(k) or "").strip().removesuffix("*").strip()
                for k in ("cType", "canonical")
            )
            typed = {"cType": ctype, "canonical": canonical or ctype}
        fields.append({"name": field, **typed})
    return fields


def _array_count(fn: dict) -> str | None:
    """The out-parameter holding the length of the array a function answers, which is no
    value of the record: an array of its record is as long as it states."""
    source = ((fn.get("shape") or {}).get("arrayReturn") or {}).get("lengthFrom") or {}
    return source.get("name") if source.get("kind") == "param" else None


def attach_records(model: dict, classes: dict, by_name: dict, taken: frozenset) -> dict:
    """The records of the model (``records``) typed from the functions answering them, each
    member of such a function carrying ``record``: the name, and for each field in order
    the out-parameter it is read from (``param``) or that it is the function's own answer
    (``result``). A function answering a ``bool`` beside its fields says with it whether
    there is a record.

    The names are the model's and the types MEOS's, so a statement the signatures
    contradict raises, as #check_class_names does for a class: a field no out-parameter
    writes, an out-parameter no field reads, a field of two types over the functions of
    one record, and a record named as a class or a struct of the catalog (``taken``). A
    field read from an array is of the array's type, and the length of the arrays
    (#_array_count) is no field."""
    entries: dict[str, list] = {}
    for spec in classes.values():
        for entry in spec["methods"] + spec.get("operators", []):
            entries.setdefault(entry["function"], []).append(entry)
    records: dict[str, dict] = {}
    for name, spec in model.get("records", {}).items():
        if name.startswith("_"):
            continue
        if name in taken or name in classes:
            raise ValueError(f"record {name}: the name of a class or a struct of the catalog")
        for fname, reads in spec["functions"].items():
            fn = by_name.get(fname)
            if fn is None:
                continue
            outs = [o for o in (fn.get("shape") or {}).get("outParams") or [] if o != _array_count(fn)]
            stated = [p for p in reads.values() if p is not None]
            if sorted(stated) != sorted(outs):
                raise ValueError(f"record {name}: {fname} writes {outs} and the model reads {stated}")
            fields = _record_fields(fn, reads)
            known = records.setdefault(name, {"doc": spec["doc"], "fields": fields})
            if known["fields"] != fields:
                raise ValueError(f"record {name}: {fname} answers {fields} and another function {known['fields']}")
            for entry in entries.get(fname, []):
                entry["record"] = {
                    "name": name,
                    "fields": [
                        {"name": f, "result": True} if p is None else {"name": f, "param": p} for f, p in reads.items()
                    ],
                }
    return records


def check_named_arrays(idl: dict) -> dict:
    """Every array a member's function fills beside the one it answers is named, so that each
    binding answers it: a column of the rows of a SQL signature is read from it, a record of
    the model holds it (#attach_records), or it flags the absent elements of the answered
    array (`arrayShape.nulls`). An array nothing names raises, since a binding answering named
    values would leave it out. A record over a function whose SQL signature states the rows
    raises too: the columns are the names of its answer in every binding. Read once the
    columns and the array shapes are stated."""
    by_name = {f["name"]: f for f in idl["functions"]}
    for cls, spec in idl["objectModel"]["classes"].items():
        for entry in spec["methods"] + spec.get("operators", []):
            fn = by_name.get(entry["function"])
            if fn is None or _array_count(fn) is None or "ooExclude" in entry:
                continue
            if entry.get("record") and any(sig.get("columns") for sig in fn.get("sqlSignatures") or []):
                raise ValueError(
                    f"record {entry['record']['name']}: the columns of the SQL signature of {fn['name']} name its rows"
                )
            named = {f.get("param") for f in (entry.get("record") or {}).get("fields") or []}
            for sig in fn.get("sqlSignatures") or []:
                named |= {c.get("from") for c in sig.get("columns") or []}
                named.add((sig.get("arrayShape") or {}).get("nulls"))
            unnamed = [a["param"] for a in fn["shape"].get("outputArrays") or [] if a["param"] not in named]
            if unnamed:
                raise ValueError(f"{cls}.{entry['ooName']}: no column or record names {unnamed} of {fn['name']}")
    return idl


def narrow_operators(idl: dict) -> int:
    """Read again the operands of the operators whose function lost a SQL signature to
    the ``compositions``, and answer how many operators state fewer pairs.

    The object model is built before #attach_wrapper_compositions moves the signatures
    of the wrappers that cast an argument first, so ``eintersects_tgeo_geo`` also
    instantiated the pair of a TPose and a Geometry, which that function refuses: the
    composition casts the pose to its point. The pairs the remaining signatures name
    (#_sql_instantiations) stay as they are, and the other operand is the class common to
    them (#_sql_other_class)."""
    model = idl.get("objectModel")
    if not model:
        return 0
    sql_classes = _sql_type_classes(model)
    parents = {n: s.get("parent") for n, s in model["lattice"].items()}
    for fam in _companion_families(model):
        parents.update((n, s.get("parent")) for n, s in model["companions"][fam]["nodes"].items() if n[0] != "_")
    by_name = {f["name"]: f for f in idl["functions"]}
    called = {c.get("call") for c in idl.get("compositions") or []}
    n = 0
    for spec in model["classes"].values():
        for entry in spec.get("operators", []):
            fn = by_name.get(entry["function"]) or {}
            if entry["function"] not in called or not entry.get("instantiations") or not fn.get("sqlSignatures"):
                continue
            stated = _sql_instantiations(fn, entry, sql_classes) or []
            kept = [p for p in entry["instantiations"] if {k: p[k] for k in ("receiverClass", "otherClass")} in stated]
            if kept == entry["instantiations"]:
                continue
            if kept:
                entry["instantiations"] = kept
            else:
                del entry["instantiations"]
            entry["otherClass"] = _sql_other_class(fn, entry, sql_classes, parents) or entry["otherClass"]
            n += 1
    return n


def attach_object_model(idl: dict, path: Path, mobilitydb_src: Path | None = None) -> dict:
    """Attach ``idl["objectModel"]`` from the canonical lattice file."""
    if not Path(path).exists():
        return idl
    model = json.loads(Path(path).read_text())

    # The lattice's type membership is MEOS's to state, so it is read from
    # meos_catalog.c at each parse rather than carried in the model file. A
    # class the model names gains the types its predicate admits, and a leaf the
    # base type the relation catalog gives it, so a type MEOS adds reaches the
    # published model with no edit here.
    catalog = locate_catalog(mobilitydb_src)
    lattice_nodes = {k: v for k, v in model["lattice"].items() if not k.startswith("_")}
    trait_nodes = {k: v for k, v in model["traits"].items() if not k.startswith("_")}
    if catalog is not None:
        cat_src = catalog.read_text(errors="ignore")
        basetypes = temptype_basetypes(cat_src)
        lattice_nodes = release_nodes(lattice_nodes, cat_src)
        check_class_names(model, cat_src)
        pred_src = membership_source(catalog)
        derive_membership(lattice_nodes, pred_src, basetypes)
        derive_membership(trait_nodes, pred_src, basetypes)
        # The path inside MobilityDB: the catalog says nothing of the machine it was derived on.
        membership = {"status": "derived", "source": "/".join(catalog.parts[-4:])}
    else:
        # Say so rather than publish an empty membership: a class naming no
        # type would be indistinguishable from one MEOS has no type for. The
        # error contract answers an unreachable source the same way.
        membership = {"status": "source-unavailable", "source": None}

    lat = _tree(lattice_nodes)
    for fam in _companion_families(model):
        _tree({k: v for k, v in model["companions"][fam]["nodes"].items() if not k.startswith("_")})

    candidates = _candidates(model)
    functions = idl.get("functions", [])
    public = {f["name"] for f in functions}

    classes: dict[str, dict] = {}
    function_to_class: dict[str, dict] = {}
    unclassified: list[str] = []

    for fn in functions:
        name = fn["name"]
        # A constructor built of all its arguments is placed with the others
        # MEOS names from what they are built of (#_built_of_its_arguments)
        if _built_of_its_arguments(fn):
            function_to_class[name] = {
                "class": None,
                "reason": "built of its arguments, a constructor of the type it returns",
            }
            unclassified.append(name)
            continue
        pref, tgt = _classify(name, candidates)
        if tgt is None:
            function_to_class[name] = {"class": None, "reason": "no-prefix-match (operator/base-helper/plumbing)"}
            unclassified.append(name)
            continue
        cls = tgt["class"]
        rec = classes.setdefault(cls, {"methods": []})
        role = _role(name)
        method = {
            "function": name,
            "role": role,
            "scope": tgt["scope"],
            "backing": name,
            "ooName": (_ever_always_ooname(name, cls, tgt) if tgt.get("everAlways") else _ooname(name, cls, pref))
            + (_value_box_suffix(tgt["valueToken"]) if tgt.get("valueToken") else "")
            + tgt.get("memberSuffix", ""),
        }
        if _oo_excluded(fn, role):
            method["ooExclude"] = True
        elif _untyped_value(fn):
            method["ooExclude"] = True
            method["ooExcludeReason"] = "untyped: C declares the value as void *"
        sugar = []
        if role == "predicate" and not method.get("ooExclude"):
            sugar.append("operator")
        if "_to_" in name:
            sugar.append("cast")
        if name.endswith("_in") or name.endswith("_out"):
            sugar.append("io")
        if sugar:
            method["ooSugar"] = sugar
        rec["methods"].append(method)
        function_to_class[name] = {
            "class": cls,
            "scope": tgt["scope"],
            "axis": tgt["axis"],
            "matchedPrefix": pref,
            "via": "prefix",
            "backing": name,
        }
        if "concreteOf" in tgt:
            function_to_class[name]["concreteOf"] = tgt["concreteOf"]
            function_to_class[name]["subtype"] = tgt["subtype"]

    # What each class's instances are a pointer to, so a binding declares its
    # wrappers from the model rather than from a map of its own.
    parents = {n: s.get("parent") for n, s in lat.items()}
    for fam in _companion_families(model):
        for n, s in model["companions"][fam]["nodes"].items():
            if not n.startswith("_"):
                parents[n] = s.get("parent")
    subtype_classes = {}
    for leaf in [n for n, s in lat.items() if s["kind"] == "leaf"]:
        for _tok, suffix, subtype in _SUBTYPE_SUFFIX:
            if leaf + suffix in classes:
                subtype_classes[leaf + suffix] = subtype
    byvalue = frozenset(_byvalue_classes(model))
    named = frozenset(
        e["name"]
        for key in ("structs", "typedefs")
        for e in idl.get(key) or []
        if isinstance(e, dict) and e.get("name")
    )
    ctypes = _class_ctypes(classes, {f["name"]: f for f in functions}, parents, subtype_classes, byvalue, named)
    for cls, ctype in ctypes.items():
        if ctype:
            classes[cls]["cType"] = ctype
        if cls in byvalue:
            classes[cls]["byValue"] = True
    check_scope_classes(classes, model)

    by_name = {f["name"]: f for f in functions}
    sql_classes = _sql_type_classes(model)

    # The constructors MEOS names from what they are built of (`float_to_tbox`),
    # before the operators: a name `<base>_to_<type>` answering a value of the
    # class `<type>` names is that class's constructor, whatever token it starts
    # with, so `numspan_tstzspan_to_tbox` is TBox.fromNumspanTstzspan and never
    # an operator of TsTzSpan, whose prefix only its second operand carries.
    still = []
    for name in unclassified:
        made = _classify_from_base(by_name[name], candidates, ctypes)
        if made is None:
            still.append(name)
            continue
        cls, entry = made
        refined = _sql_return_class(by_name[name], sql_classes, parents)
        if refined and refined != cls and cls in _ancestors_of(refined, parents):
            entry["refinedFrom"] = cls
            cls = refined
        spec = classes.setdefault(cls, {"methods": []})
        if any(m["ooName"] == entry["ooName"] for m in spec["methods"]):
            still.append(name)
            continue
        spec["methods"].append(entry)
        function_to_class[name] = {
            "class": cls,
            "scope": "fromBase",
            "axis": "fromBase",
            "via": "fromBase",
            "backing": name,
        }
    unclassified = still

    # The operators no prefix reaches, now that each class states its C type.
    still = []
    for name in unclassified:
        op = _classify_operator(by_name[name], candidates, ctypes)
        if op is None:
            still.append(name)
            continue
        cls, entry = op
        refined = _sql_receiver_class(by_name[name], entry, sql_classes, parents)
        if refined and refined != cls and cls in _ancestors_of(refined, parents):
            entry["refinedFrom"] = cls
            cls = refined
        other = _sql_other_class(by_name[name], entry, sql_classes, parents) or _token_other_class(
            by_name[name], entry, candidates, ctypes
        )
        if other:
            entry["otherClass"] = other
        pairs = _sql_instantiations(by_name[name], entry, sql_classes)
        if pairs:
            entry["instantiations"] = pairs
        classes.setdefault(cls, {"methods": []}).setdefault("operators", []).append(entry)
        function_to_class[name] = {
            "class": cls,
            "scope": "operator",
            "axis": "operator",
            "via": "operator",
            "backing": name,
        }
    unclassified = still

    # The writers of an array of values, members of the class of its elements.
    for name in unclassified:
        made = _classify_array_writer(by_name[name], classes, candidates)
        if made is None:
            continue
        cls, entry = made
        classes[cls]["methods"].append(entry)
        function_to_class[name] = {"class": cls, "scope": "array", "axis": "array", "via": "array", "backing": name}
    unclassified = [n for n in unclassified if function_to_class[n]["class"] is None]

    # What is left and a user calls belongs to the class of its first SQL argument, or to
    # the module where that is no value of a class.
    for name in unclassified:
        made = _classify_by_first_argument(by_name[name], sql_classes, parents, ctypes, byvalue)
        for cls, entry in made:
            kind = "operators" if entry["scope"] == "operator" else "methods"
            classes.setdefault(cls, {"methods": []}).setdefault(kind, []).append(entry)
        if made:
            function_to_class[name] = {
                "class": made[0][0],
                "scope": made[0][1]["scope"],
                "axis": "firstArgument",
                "via": "firstArgument",
                "backing": name,
            }
            if len(made) > 1:
                function_to_class[name]["classes"] = [cls for cls, _entry in made]
    unclassified = [n for n in unclassified if function_to_class[n]["class"] is None]
    module = _module_functions([by_name[n] for n in unclassified if not _is_plumbing(by_name[n])], parents, sql_classes)
    for entry in module:
        function_to_class[entry["function"]] = {
            "class": None,
            "scope": "module",
            "axis": "module",
            "via": "module",
            "backing": entry["function"],
        }
    held = {e["function"] for e in module}
    unclassified = [n for n in unclassified if n not in held]
    _sql_named_operators(classes, by_name, parents)
    _sql_named_methods(classes, by_name, parents)
    _sql_named_lifted_operations(classes, by_name)
    _sql_named_class_operations(classes, by_name)
    _sql_spelled_oonames(classes, by_name)
    _sql_named_restrictions(classes, by_name)
    _reflected_by_commutator(classes, by_name)
    _sql_named_instantiations(classes, by_name, sql_classes)

    # What a member called on a value answers, where its C return type names
    # the template and every SQL signature answers the receiver's own type.
    for cls, spec in classes.items():
        for entry in spec["methods"] + spec.get("operators", []):
            fn = by_name.get(entry["function"])
            if fn is None:
                continue
            at = 1 if entry.get("receiver") == "right" else 0
            params = fn.get("params") or []
            if len(params) <= at or not _operator_receiver(params[at], cls, ctypes):
                continue
            if _answers_receiver(fn, at, sql_classes):
                entry["answersReceiver"] = True
                continue
            pairs = _sql_return_instantiations(fn, at, sql_classes)
            if pairs:
                entry["returnInstantiations"] = pairs

    # The member counting a collection's members, once every class holds all its
    # methods: the n-th accessor a count pairs with may sit on a class below it.
    relations = idl.get("typeRelations") or (type_relations(catalog) if catalog else {})
    _mark_collection_sizes(classes, by_name, function_to_class, parents, relations.get("byBase") or {})

    taken = frozenset(e["name"] for e in idl.get("structs") or [] if e.get("name"))
    records = attach_records(model, classes, by_name, taken)

    # Error contract
    errors = dict(model["errors"])
    errors["base"] = ERROR_BASE
    errors["codes"] = [
        dict(c, exception=exception_name(c["name"])) if c["value"] else dict(c) for c in model["errors"]["codes"]
    ]
    if mobilitydb_src and Path(mobilitydb_src).exists():
        raises = _scan_errors(Path(mobilitydb_src), public)
        errors["status"] = "scanned"
        errors["raises"] = raises
        errors["raisesCount"] = len(raises)
    else:
        errors["status"] = "source-unavailable"
        errors["raises"] = {}
        errors["raisesCount"] = 0

    leaves = sorted(n for n, s in lat.items() if s["kind"] == "leaf")
    abstracts = sorted(n for n, s in lat.items() if s["kind"] in ("root", "abstract"))
    companion_nodes = {n for fam in _companion_families(model) for n in model["companions"][fam]["nodes"]}
    concretes = sorted(c for c in classes if c not in lat and c not in companion_nodes)

    idl["objectModel"] = {
        "provenance": model["provenance"],
        "axes": model["axes"],
        "membership": membership,
        "lattice": lat,
        "traits": model["traits"],
        "companions": model["companions"],
        "records": records,
        "algebra": model["algebra"],
        "errors": errors,
        "scope": model["scope"],
        "notes": model["notes"],
        "corrections": model["corrections"],
        "classes": classes,
        "functions": module,
        "functionToClass": function_to_class,
        "summary": {
            "latticeNodes": len(lat),
            "abstractClasses": abstracts,
            "leafClasses": leaves,
            "concreteClasses": concretes,
            "classesWithMethods": len(classes),
            "functionsClassified": len(functions) - len(unclassified),
            "functionsTotal": len(functions),
            "unclassified": len(unclassified),
            "unclassifiedNames": sorted(unclassified),
            "coveragePct": (
                round((len(functions) - len(unclassified)) * 100 / len(functions), 1) if functions else 0.0
            ),
            "errorStatus": errors["status"],
            "ooMethods": sum(len(c["methods"]) for c in classes.values()),
            "ooExcluded": sum(1 for c in classes.values() for m in c["methods"] if m.get("ooExclude")),
        },
    }
    return idl
