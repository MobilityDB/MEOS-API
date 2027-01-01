"""A function keeps only the signatures of the types it serves."""

import json
import tempfile
import unittest
from pathlib import Path

from parser.typescope import (
    EVERY_OVERLOAD,
    SQL_ALIASES,
    TypeFacts,
    declared_scopes,
    scope_of,
    scoped_signatures,
    signatures_for,
    sql_spellings,
)

META = Path(__file__).resolve().parent.parent / "meta" / "type-scope.json"

# `Set_values` is the body behind getValues(intset), getValues(cbufferset) and
# fourteen more, so its signature list is the union over all of them.
SET_VALUES = [
    {"args": ["intset"], "ret": "integer[]", "sqlName": "getValues"},
    {"args": ["cbufferset"], "ret": "cbuffer[]", "sqlName": "getValues"},
    {"args": ["npointset"], "ret": "npoint[]", "sqlName": "getValues"},
]


class SignatureFilterTests(unittest.TestCase):
    def test_a_typed_function_keeps_only_its_own_overload(self):
        kept = signatures_for("intset_values", SET_VALUES, {"intset"})
        self.assertEqual([s["args"] for s in kept], [["intset"]])

    def test_each_sibling_keeps_a_different_overload(self):
        for scope, arg in (({"cbufferset"}, "cbufferset"), ({"npointset"}, "npointset")):
            kept = signatures_for("x", SET_VALUES, scope)
            self.assertEqual([s["args"] for s in kept], [[arg]])

    def test_a_generic_function_keeps_every_overload(self):
        kept = signatures_for("temporal_shift_time", SET_VALUES, EVERY_OVERLOAD)
        self.assertEqual(len(kept), len(SET_VALUES))

    def test_a_scope_serving_none_of_them_keeps_none(self):
        """What a mistagged @csqlfn looks like: the function names a wrapper
        whose overloads it does not serve."""
        self.assertEqual(signatures_for("span_to_spanset", SET_VALUES, {"intspan"}), [])

    def test_the_return_type_also_places_a_signature(self):
        """An I/O function is named by what it returns, not by its cstring argument."""
        sigs = [
            {"args": ["cstring"], "ret": "bigintset", "sqlName": "bigintset_in"},
            {"args": ["cstring"], "ret": "intset", "sqlName": "intset_in"},
        ]
        kept = signatures_for("bigintset_in", sigs, {"bigintset"})
        self.assertEqual([s["ret"] for s in kept], ["bigintset"])

    def test_a_scope_matches_the_sql_spelling_of_its_types(self):
        """SQL says `integer` where meostype_name says `int4`."""
        self.assertEqual(sql_spellings({"int4"}), {"int4", "integer"})
        sigs = [{"args": ["integer"], "ret": "intspan", "sqlName": "span"}]
        self.assertEqual(len(signatures_for("int_to_span", sigs, {"int4"})), 1)

    def test_every_sql_alias_target_differs_from_its_meos_spelling(self):
        for meos, sql in SQL_ALIASES.items():
            self.assertNotEqual(meos, sql)


class DeclaredScopeTests(unittest.TestCase):
    def test_the_declared_file_matches_its_schema_shape(self):
        doc = json.loads(META.read_text())
        for name, entry in doc["scopes"].items():
            self.assertTrue(entry["note"], f"{name} states no reason")
            types = entry["types"]
            self.assertTrue(types == EVERY_OVERLOAD or isinstance(types, list), f"{name} has an unusable scope")

    def test_declared_scopes_reads_every_entry(self):
        doc = json.loads(META.read_text())
        self.assertEqual(set(declared_scopes()), set(doc["scopes"]))


def cell_facts():
    """The type facts of the three cell grids as meos_catalog.c states them: each base type and
    the set built over it, in the fields #TypeFacts reads from that file, so no tree is needed."""
    facts = TypeFacts.__new__(TypeFacts)
    grids = ("h3index", "quadbin", "s2cell")
    facts.name = {}
    facts.names = set(grids) | {g + "set" for g in grids}
    facts.klass, facts.validate = {}, {}
    facts.container = {g: {g + "set"} for g in grids}
    return facts


class CParamScopeTests(unittest.TestCase):
    """A value-first set operation delegating to its set-first twin states its scope only through
    its C parameter, as union_bigint_set does through `int64`; built as #SignatureFilterTests is,
    over synthetic inputs."""

    def scope(self, fn, ctype):
        params = {fn: f"{ctype} cell, const Set *s)"}
        bodies = {fn: f"Set *\n{fn}({ctype} cell, const Set *s)\n{{\n  return x(s, cell);\n}}"}
        return scope_of(fn, cell_facts(), bodies, params)

    def test_every_cell_grid_names_its_base_type_through_its_c_typedef(self):
        self.assertEqual(self.scope("union_h3index_set", "H3Index"), ({"h3index", "h3indexset"}, "cparam"))
        self.assertEqual(self.scope("union_quadbin_set", "Quadbin"), ({"quadbin", "quadbinset"}, "cparam"))
        # the C typedef is not the type name lowercased: S2CellId spells s2cell
        self.assertEqual(self.scope("union_s2cell_set", "S2CellId"), ({"s2cell", "s2cellset"}, "cparam"))


_TYPE_NAMES = (
    "static const char *MEOS_TYPE_NAMES[] =\n{\n"
    '  [T_INT4] = "int4",\n  [T_INTSET] = "intset",\n'
    '  [T_INTSPAN] = "intspan",\n  [T_INTSPANSET] = "intspanset",\n};\n'
)

# The catalog as master states it: a designated initializer per type, predicates
# over `MeosType`.
_CATALOG_DESIGNATED = (
    _TYPE_NAMES + "static const reltype_catalog_struct MEOS_RELTYPE_CATALOG[] =\n{\n"
    "  [T_INTSET] = { .settype_basetype = T_INT4 },\n"
    "  [T_INTSPAN] = { .spantype_basetype = T_INT4 },\n"
    "  [T_INTSPANSET] = { .spansettype_spantype = T_INTSPAN },\n"
    "};\n"
    "bool\nset_type(MeosType type)\n{\n  if (type == T_INTSET)\n    return true;\n}\n"
)

# The catalog as a release line older than the rename states it (stable-1.3): a table
# of {outer, inner} pairs headed by the relation's names, predicates over `meosType`.
_CATALOG_PAIRS = (
    _TYPE_NAMES + "static const settype_catalog_struct MEOS_SETTYPE_CATALOG[] =\n{\n"
    "  /* settype        basetype */\n  {T_INTSET,        T_INT4},\n};\n"
    "static const spantype_catalog_struct MEOS_SPANTYPE_CATALOG[] =\n{\n"
    "  /* spantype       basetype */\n  {T_INTSPAN,       T_INT4},\n};\n"
    "static const spansettype_catalog_struct MEOS_SPANSETTYPE_CATALOG[] =\n{\n"
    "  /* spansettype    spantype */\n  {T_INTSPANSET,    T_INTSPAN},\n};\n"
    "bool\nset_type(meosType type)\n{\n  if (type == T_INTSET)\n    return true;\n}\n"
)


def facts_from(catalog_text):
    """#TypeFacts read from a meos/ tree holding only the given meos_catalog.c."""
    root = Path(tempfile.mkdtemp())
    (root / "src" / "temporal").mkdir(parents=True)
    (root / "include").mkdir()
    (root / "src" / "temporal" / "meos_catalog.c").write_text(catalog_text)
    return TypeFacts(root)


class CatalogShapeTests(unittest.TestCase):
    """#TypeFacts reads the container relations and the class predicates of either shape of
    meos_catalog.c, over synthetic inputs as #CParamScopeTests is built."""

    def test_both_shapes_read_the_same_containers(self):
        expected = {"int4": {"intset", "intspan"}, "intspan": {"intspanset"}}
        self.assertEqual(facts_from(_CATALOG_DESIGNATED).container, expected)
        self.assertEqual(facts_from(_CATALOG_PAIRS).container, expected)

    def test_both_shapes_read_the_class_predicates(self):
        self.assertEqual(facts_from(_CATALOG_DESIGNATED).klass, {"set_type": {"intset"}})
        self.assertEqual(facts_from(_CATALOG_PAIRS).klass, {"set_type": {"intset"}})

    def test_a_pair_table_of_no_known_relation_is_not_read(self):
        other = _TYPE_NAMES + (
            "static const x MEOS_OTHER_CATALOG[] =\n{\n  /* outer   unrelated */\n  {T_INTSET, T_INT4},\n};\n"
        )
        self.assertEqual(facts_from(other).container, {})


# `Tsequence_from_base_tstzset` is the body behind tint(integer, tstzset),
# tjsonb(jsonb, tstzset) and seventeen more, every one taking the tstzset.
FROM_BASE_TSTZSET = [
    {"args": ["integer", "tstzset"], "ret": "tint", "sqlName": "tint"},
    {"args": ["jsonb", "tstzset"], "ret": "tjsonb", "sqlName": "tjsonb"},
    {"args": ["geometry", "tstzset"], "ret": "tgeometry", "sqlName": "tgeometry"},
]


def jsonb_facts():
    """The type facts the constructors from a base value and a timestamp set read, in the fields
    #TypeFacts reads from meos_catalog.c, as #cell_facts states those of the cell grids."""
    facts = TypeFacts.__new__(TypeFacts)
    facts.name = {"T_JSONB": "jsonb", "T_TSTZSET": "tstzset"}
    facts.names = {"jsonb", "jsonbset", "tjsonb", "tstzset"}
    facts.klass = {}
    facts.validate = {"VALIDATE_TSTZSET": {"tstzset"}}
    facts.container = {"jsonb": {"jsonbset", "tjsonb"}}
    return facts


class SharedWrapperScopeTests(unittest.TestCase):
    """A scope discriminates the signatures of a shared wrapper only when it rules some out;
    built as #CParamScopeTests is, over synthetic inputs."""

    def kept(self, fn, ctype, body, declared=None):
        params = {fn: f"const {ctype} v, const Set *s)"}
        bodies = {fn: f"Temporal *\n{fn}(const {ctype} v, const Set *s)\n{{\n{body}\n}}"}
        return scoped_signatures(fn, FROM_BASE_TSTZSET, jsonb_facts(), bodies, params, declared or {})

    def test_a_scope_every_signature_takes_gives_way_to_the_next_signal(self):
        # VALIDATE_TSTZSET states the time argument every claimant shares; the C type of the
        # value parameter states the type this one serves
        kept, signal = self.kept("tjsonbseq_from_base_tstzset", "Jsonb *", "  VALIDATE_TSTZSET(s, NULL);")
        self.assertEqual(signal, "cparam")
        self.assertEqual([s["ret"] for s in kept], ["tjsonb"])

    def test_the_first_signal_stands_when_none_rules_a_signature_out(self):
        # the generic constructor takes its value as a Datum, so nothing narrows it
        kept, signal = self.kept("tsequence_from_base_tstzset", "Datum", "  VALIDATE_TSTZSET(s, NULL);")
        self.assertEqual(signal, "validate")
        self.assertEqual(kept, FROM_BASE_TSTZSET)

    def test_a_first_signal_that_rules_signatures_out_is_taken(self):
        kept, signal = self.kept("tjsonbseq_from_base_tstzset", "Jsonb *", "  return x(v, s, T_JSONB);")
        self.assertEqual(signal, "meostype")
        self.assertEqual([s["ret"] for s in kept], ["tjsonb"])

    def test_a_declared_scope_is_taken_as_stated(self):
        kept, signal = self.kept(
            "tjsonbseq_from_base_tstzset",
            "Jsonb *",
            "  VALIDATE_TSTZSET(s, NULL);",
            {"tjsonbseq_from_base_tstzset": EVERY_OVERLOAD},
        )
        self.assertEqual(signal, "declared")
        self.assertEqual(kept, FROM_BASE_TSTZSET)


IDL = Path(__file__).resolve().parent.parent / "output" / "meos-idl.json"


class DeclaredScopeContractTests(unittest.TestCase):
    """Over the generated catalog, as #CodecContractTests of tests/test_codecs.py reads it: a
    function declared generic serves every overload its wrapper declares."""

    def setUp(self):
        if not IDL.exists():
            self.skipTest(f"{IDL} not generated; run `python run.py` first")
        self.fns = {f["name"]: f for f in json.loads(IDL.read_text())["functions"]}

    def test_the_array_accessors_serve_every_temporal_type(self):
        for name in ("temporal_instants", "temporal_sequences", "temporal_segments"):
            first = {s["args"][0] for s in self.fns[name].get("sqlSignatures") or ()}
            self.assertTrue(
                {"tint", "tfloat", "ttext", "tgeompoint", "tgeogpoint"} <= first, f"{name} serves {sorted(first)}"
            )

    def test_append_and_merge_serve_every_temporal_type(self):
        # as #test_the_array_accessors_serve_every_temporal_type: the bool expand parameter of
        # temporal_append_tsequence and the trgeometry branch of temporal_merge read as scopes,
        # keeping tbool and trgeometry alone
        for name in ("temporal_append_tsequence", "temporal_merge", "temporal_merge_array"):
            first = {s["args"][0].rstrip("[]") for s in self.fns[name].get("sqlSignatures") or ()}
            self.assertTrue(
                {"tbool", "tint", "tfloat", "ttext", "tgeompoint", "tgeogpoint", "trgeometry"} <= first,
                f"{name} serves {sorted(first)}",
            )

    def test_the_array_writer_serves_every_spatiotemporal_type(self):
        # as #test_append_and_merge_serve_every_temporal_type: the int count and maxdd of
        # tspatialarr_as_ewkt read as a scope, keeping the signatures naming an integer alone.
        # A point cloud array takes no digits, maxdd the default its wrapper copies to a local.
        sigs = {s["args"][0]: s for s in self.fns["tspatialarr_as_ewkt"].get("sqlSignatures") or ()}
        self.assertTrue(
            {"tgeompoint[]", "tgeometry[]", "tcbuffer[]", "tnpoint[]", "tpose[]", "trgeometry[]"} <= set(sigs),
            f"tspatialarr_as_ewkt serves {sorted(sigs)}",
        )
        for name in ("tpcpoint[]", "tpcpatch[]"):
            self.assertEqual(sigs[name]["args"], [name])
            self.assertEqual(sigs[name]["boundArgs"], {"maxdd": "OUT_DEFAULT_DECIMAL_DIGITS"})


if __name__ == "__main__":
    unittest.main()
