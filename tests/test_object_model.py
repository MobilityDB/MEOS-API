"""Unit tests + drift gate for the explicit object model.

Runs without libclang or pytest:  python3 tests/test_object_model.py

The DriftGate re-derives every lattice membership set from the MobilityDB
sources (the predicate bodies, MEOS_TEMPTYPE_CATALOG, the tempSubtype and
errorCode enums) and asserts the curated meta matches — so the source of
truth cannot silently drift away from MEOS.
"""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from parser.object_model import (
    ERROR_BASE,
    MembershipUnavailable,
    _scan_errors,
    attach_object_model,
    byreference_basetypes,
    check_class_names,
    check_named_arrays,
    derive_membership,
    exception_name,
    find_mobilitydb_src,
    membership_source,
    narrow_operators,
    predicate_temptypes,
    release_nodes,
)
from parser.typerelations import bbox_types, temptype_basetypes, type_camel_names

MODEL = ROOT / "meta" / "object-model.json"
_INTERNAL = {"T_TDOUBLE2", "T_TDOUBLE3", "T_TDOUBLE4"}  # not public classes

#: Temporal types MEOS admits that no leaf class models yet, so the lattice
#: cannot express them and a binding projected from it reaches them only
#: through the flat C surface. This set is a RATCHET, not a permission: the
#: coverage test compares against it exactly, so a new uncovered type fails the
#: suite, and giving one of these a class fails it too until the entry goes.
#:
#: The three cell-index families are one open question rather than three: H3,
#: quadbin and S2 are the same kind of thing — a temporal value over a discrete
#: global grid — and whether they sit under a shared abstract parent, the way
#: TPoint groups TGeomPoint and TGeogPoint, is a taxonomy decision the model
#: owner makes. The other three have obvious homes beside their siblings.
_UNMODELLED: set = set()


def _nodes(d):
    return {k: v for k, v in d.items() if not k.startswith("_")}


class ModelFileTests(unittest.TestCase):
    def setUp(self):
        self.d = json.loads(MODEL.read_text())
        self.lat = _nodes(self.d["lattice"])

    def test_lattice_is_a_well_formed_tree(self):
        roots = [n for n, s in self.lat.items() if s["parent"] is None]
        self.assertEqual(roots, ["Temporal"])
        for n, s in self.lat.items():
            if s["parent"] is not None:
                self.assertIn(s["parent"], self.lat, f"{n} parent missing")
            # no cycle: walking parents terminates at the root
            seen, p = {n}, s["parent"]
            while p:
                self.assertNotIn(p, seen, f"cycle through {n}")
                seen.add(p)
                p = self.lat[p]["parent"]
            self.assertIn("Temporal", seen | {n})

    def test_node_kinds_consistent(self):
        for n, s in self.lat.items():
            self.assertIn(s["kind"], ("root", "abstract", "leaf"))
            if s["kind"] == "leaf":
                # A leaf names the ONE type it models; its base type is the
                # catalog's to give and is derived onto the attached model.
                self.assertEqual(len(s["temptypes"]), 1, n)
            if s["kind"] in ("root", "abstract"):
                self.assertIsNotNone(s.get("predicate"), n)

    def test_companions_are_well_formed_trees(self):
        fams = _nodes(self.d["companions"])
        self.assertEqual(set(fams), {"Box", "Collection", "Value"})
        for fam in fams:
            nodes = _nodes(self.d["companions"][fam]["nodes"])
            roots = [n for n, s in nodes.items() if s["parent"] is None]
            self.assertEqual(len(roots), 1, fam)
            for n, s in nodes.items():
                if s["parent"]:
                    self.assertIn(s["parent"], nodes)
                if s["kind"] == "leaf":
                    # A leaf names the ONE type it models, and a null says MEOS
                    # registers it in no enum — stated rather than left out,
                    # since an absent field reads the same as one nobody wrote.
                    self.assertIn("temptype", s, n)
                    if s["temptype"] is None:
                        self.assertTrue(s.get("doc"), n)

    def test_traits_are_not_inheritance(self):
        # geometry/geodetic is a TRAIT axis, never a parent (no diamond).
        trait_preds = {t["predicate"] for t in _nodes(self.d["traits"]).values()}
        for s in self.lat.values():
            self.assertNotIn(s.get("predicate"), trait_preds)

    def test_corrections_well_formed_and_unique(self):
        items = self.d["corrections"]["items"]
        ids = [c["id"] for c in items]
        self.assertEqual(len(ids), len(set(ids)), "duplicate correction id")
        for c in items:
            self.assertIn(c["side"], ("meos", "pymeos"))
            for k in ("location", "observed", "suggested"):
                self.assertTrue(c[k].strip(), c["id"])

    def test_matches_manual_figure_7_1(self):
        # The MobilityDB manual Ch.7 Figure 7.1 is authoritative for the
        # conceptual spatial tree. The model must contain exactly the
        # figure's spatial nodes plus the additions `modelAdds` records, each
        # named by its first word (TPoint, OM-M6; the types the figure draws
        # no node for), and the figure's parent edges must hold.
        man = self.d["provenance"]["manual"]
        spatial = {n for n in self.lat if n == "TSpatial" or self._under(n, "TSpatial")}
        adds = {a.split()[0] for a in man["modelAdds"]}
        self.assertIn("TPoint", adds)
        self.assertEqual(spatial, set(man["figureNodes"]) | adds)
        # TGeo -> {TGeometry, TGeography, TGeomPoint, TGeogPoint} (via TPoint)
        for child in ("TGeometry", "TGeography"):
            self.assertEqual(self.lat[child]["parent"], "TGeo")
        for pt in ("TGeomPoint", "TGeogPoint"):
            self.assertEqual(self.lat[pt]["parent"], "TPoint")
        self.assertEqual(self.lat["TPoint"]["parent"], "TGeo")
        self.assertEqual(self.lat["TGeo"]["parent"], "TSpatial")
        # TSpatial -> {TGeo, TCBuffer, TNPoint, TPose, TRGeometry}
        for leaf in ("TCBuffer", "TNPoint", "TPose", "TRGeometry"):
            self.assertEqual(self.lat[leaf]["parent"], "TSpatial")
        # the broad TGeo == tgeo_type_all (manual), not the narrow predicate
        self.assertEqual(self.lat["TGeo"]["predicate"], "tgeo_type_all")
        self.assertEqual(self.lat["TGeo"]["apiPredicate"], "tgeo_type")

    def _under(self, node, root):
        p = self.lat[node]["parent"]
        while p:
            if p == root:
                return True
            p = self.lat[p]["parent"]
        return False

    def test_scope_keeps_special_types_in(self):
        for fam in ("cbuffer", "npoint", "pose", "rgeo"):
            self.assertIn(fam, self.d["scope"]["inScopeTypeFamilies"])
        self.assertNotIn("excludedFamilies", self.d)
        self.assertIn("never deferred or excluded", self.d["scope"]["note"])


class AttachTests(unittest.TestCase):
    CASES = {
        "temporal_merge": ("Temporal", "superclass"),
        "tnumber_integral": ("TNumber", "family"),
        "tpoint_speed": ("TPoint", "family"),
        "tgeo_centroid": ("TGeo", "family"),
        "tfloat_degrees": ("TFloat", "exact"),
        "tfloatinst_make": ("TFloatInst", "constructor"),
        "tfloatseqset_from_base_tstzspanset": ("TFloatSeqSet", "constructor"),
        "tgeompointinst_make": ("TGeomPointInst", "constructor"),
        # the constructor of a subtype of an abstract class builds the leaf its
        # value decides, so it is the abstract class's
        "tpointinst_make": ("TPoint", "constructor"),
        "tgeoseq_from_base_tstzspan": ("TGeo", "constructor"),
        "trgeoinst_make": ("TRGeometryInst", "constructor"),
        "trgeo_affine": ("TRGeometry", "exact"),
        "tsequenceset_make": ("TSequenceSet", "subtype"),
        "tcbuffer_make": ("TCBuffer", "exact"),
        "span_lower": ("Span", "companion"),
        "intset_make": ("IntSet", "companion"),
        "stbox_expand": ("STBox", "companion"),
    }

    def _attach(self, names):
        return attach_object_model({"functions": [{"name": n} for n in names]}, MODEL, None)

    def test_classification(self):
        idl = self._attach(list(self.CASES) + ["add_int_int"])
        ftc = idl["objectModel"]["functionToClass"]
        for fn, (cls, scope) in self.CASES.items():
            self.assertEqual(ftc[fn]["class"], cls, fn)
            self.assertEqual(ftc[fn]["scope"], scope, fn)
            self.assertEqual(ftc[fn]["backing"], fn)  # by construction
        # honest unclassified — never force-fitted
        self.assertIsNone(ftc["add_int_int"]["class"])
        self.assertIn("no-prefix-match", ftc["add_int_int"]["reason"])

    def test_the_writer_of_an_array_is_a_member_of_the_class_of_its_elements(self):
        def writer(name, element, sql):
            return {
                "name": name,
                "api": "public",
                "sqlfn": sql,
                "shape": {"inputArrays": [{"param": "arr", "element": {"c": element}}]},
            }

        idl = attach_object_model(
            {
                "functions": [
                    {"name": "temporal_out"},
                    {"name": "tspatial_as_text"},
                    {"name": "tposechain_as_geopose"},
                    writer("temparr_out", "Temporal *", "asText"),
                    writer("tspatialarr_as_text", "Temporal *", "asText"),
                    writer("tposechainarr_as_geopose", "Temporal *", "asGeoPose"),
                    writer("temparr_round", "Temporal *", "round"),
                ]
            },
            MODEL,
            None,
        )
        om = idl["objectModel"]
        members = {
            m["function"]: (cls, m["ooName"])
            for cls, spec in om["classes"].items()
            for m in spec["methods"]
            if m["scope"] == "array"
        }
        self.assertEqual(
            members,
            {
                "temparr_out": ("Temporal", "asTextArray"),
                "tspatialarr_as_text": ("TSpatial", "asTextArray"),
                "tposechainarr_as_geopose": ("TPoseChain", "asGeoPoseArray"),
            },
        )
        self.assertEqual(om["functionToClass"]["temparr_out"]["class"], "Temporal")
        # a function of an array that writes nothing is no member of a class
        self.assertIsNone(om["functionToClass"]["temparr_round"]["class"])

    @staticmethod
    def _called(name, sqlfn, ctypes, *sigs, operator=None, api="public"):
        """A function with typed parameters and the SQL signatures ``(args, ret)``."""
        signatures = [{"args": args, "ret": ret} for args, ret in sigs]
        for sig in signatures:
            if operator:
                sig["operator"] = {"symbol": operator}
        return {
            "name": name,
            "api": api,
            "sqlfn": sqlfn,
            "params": [{"name": f"p{i}", "cType": t, "canonical": t} for i, t in enumerate(ctypes)],
            "returnType": {"c": "int", "canonical": "int"},
            "sqlSignatures": signatures,
        }

    # The functions no name rule reaches, with one of each class that states its C type
    LEFT_OVER = [
        ("h3_grid_ring", "h3GridRing", ["uint64_t", "int"], (["h3index", "integer"], "h3indexset")),
        (
            "line_locate_point",
            "lineLocatePoint",
            ["const GSERIALIZED *", "const GSERIALIZED *"],
            (["geography", "geography"], "float"),
            (["geometry", "geometry"], "float"),
        ),
        (
            "tpointcloud_tpcboxes",
            "tpcboxes",
            ["const Temporal *", "int *"],
            (["tpcpatch"], "tpcbox[]"),
            (["tpcpoint"], "tpcbox[]"),
        ),
        ("srs_srid", "srsSRID", ["const char *"], (["text"], "integer")),
        ("meos_version", "meosVersion", [], ([], "text")),
        ("float_round", "round", ["double", "int"], (["float", "integer"], "float")),
        ("posearr_round", "round", ["const Pose **", "int", "int"], (["pose[]", "integer"], "pose[]")),
        ("geompoint_make2d", "makePoint", ["int32", "double"], (["float", "integer"], "geometry")),
        ("geompoint_make3d", "makePoint", ["int32", "double"], (["float", "integer"], "geometry")),
    ]

    def _left_over(self):
        functions = [self._called(name, sql, ctypes, *sigs) for name, sql, ctypes, *sigs in self.LEFT_OVER]
        functions.append(
            self._called(
                "contains_numspan_tnumber",
                "tboxContains",
                ["const Span *", "const Temporal *"],
                (["floatspan", "tfloat"], "boolean"),
                (["intspan", "tint"], "boolean"),
                operator="@>",
            )
        )
        functions += [
            self._called("int_extent_transfn", "extent", ["Span *", "int"], (["intspan", "integer"], "intspan")),
            self._called("h3_plumbing", "h3Plumbing", ["uint64_t"], (["h3index"], "h3index"), api="internal"),
            {"name": "add_int_int", "api": "public", "params": []},
        ]
        # what states the C type of each class
        for name, ctype in (
            ("temporal_start", "const Temporal *"),
            ("tpcpoint_start", "const Temporal *"),
            ("tpcpatch_start", "const Temporal *"),
            ("intspan_start", "const Span *"),
            ("floatspan_start", "const Span *"),
            ("geom_start", "const GSERIALIZED *"),
            ("geog_start", "const GSERIALIZED *"),
            ("text_start", "const text *"),
        ):
            functions.append({"name": name, "api": "public", "params": [{"name": "v", "cType": ctype}]})
        return attach_object_model({"functions": functions}, MODEL, None)["objectModel"]

    def test_a_function_without_a_class_belongs_to_that_of_its_first_sql_argument(self):
        om = self._left_over()
        members = sorted(
            (m["function"], cls, m["ooName"], m.get("otherClass"))
            for cls, spec in om["classes"].items()
            for m in spec["methods"] + spec.get("operators", [])
            if om["functionToClass"][m["function"]]["via"] == "firstArgument"
        )
        self.assertEqual(
            members,
            [
                # each number span with the temporal number it is compared with
                ("contains_numspan_tnumber", "FloatSpan", "contains", "TFloat"),
                ("contains_numspan_tnumber", "IntSpan", "contains", "TInt"),
                # passed by value, and named as SQL names it
                ("h3_grid_ring", "H3Index", "h3GridRing", None),
                # geometry and geography are all the classes below Geo
                ("line_locate_point", "Geo", "lineLocatePoint", None),
                # two of the many classes below TSpatial, which refuses the function elsewhere
                ("tpointcloud_tpcboxes", "TPCPatch", "tpcboxes", None),
                ("tpointcloud_tpcboxes", "TPCPoint", "tpcboxes", None),
            ],
        )
        self.assertEqual(om["functionToClass"]["tpointcloud_tpcboxes"]["classes"], ["TPCPatch", "TPCPoint"])

    def test_a_function_whose_first_argument_has_no_class_is_one_of_the_module(self):
        om = self._left_over()
        self.assertEqual(
            {e["function"]: e["ooName"] for e in om["functions"]},
            {
                # a char * is no value of a class, though SQL writes it text
                "srs_srid": "srsSRID",
                "meos_version": "meosVersion",
                "float_round": "round",
                # one name of SQL, told apart for a binding without overloading
                "posearr_round": "roundPoseArray",
                "geompoint_make2d": "makePoint2d",
                "geompoint_make3d": "makePoint3d",
            },
        )
        self.assertEqual(om["functionToClass"]["meos_version"]["via"], "module")
        # the step of an aggregate, an internal function and one SQL does not name stay out
        left = om["summary"]["unclassifiedNames"]
        for name in ("int_extent_transfn", "h3_plumbing", "add_int_int"):
            self.assertIn(name, left)
        self.assertNotIn("meos_version", left)

    @staticmethod
    def _fn(name, *ctypes):
        """A public function with typed parameters, built as
        #test_a_raster_is_a_class_its_functions_are_methods_of builds its."""
        return {"name": name, "api": "public", "params": [{"name": f"p{i}", "cType": c} for i, c in enumerate(ctypes)]}

    def _operators(self, *fns):
        """The model over `fns`, beside a receiver-role method per class so each
        class states its cType, as #test_classification attaches its cases;
        answers the model and each operator's (class, entry)."""
        idl = attach_object_model(
            {
                "functions": [
                    self._fn("tfloat_min_value", "const Temporal *"),
                    self._fn("stbox_xmin", "const STBox *"),
                    self._fn("span_lower", "const Span *"),
                    *fns,
                ]
            },
            MODEL,
            None,
        )
        om = idl["objectModel"]
        return om, {o["function"]: (cls, o) for cls, spec in om["classes"].items() for o in spec.get("operators", [])}

    def test_an_operator_is_a_member_of_its_first_operand(self):
        # The receiver-typed rule of #_classify_operator, beside the prefix
        # rule #test_classification covers.
        om, ops = self._operators(
            self._fn("ever_eq_tfloat_float", "const Temporal *", "double"),
            self._fn("nad_tfloat_tbox", "const Temporal *", "const TBox *"),
            self._fn("left_stbox_stbox", "const STBox *", "const STBox *"),
            self._fn("union_span_span", "const Span *", "const Span *"),
        )
        got = {f: (c, o["ooName"], o["receiver"], o.get("other")) for f, (c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "ever_eq_tfloat_float": ("TFloat", "everEq", "left", "float"),
                "nad_tfloat_tbox": ("TFloat", "nad", "left", "tbox"),
                "left_stbox_stbox": ("STBox", "left", "left", "stbox"),
                "union_span_span": ("Span", "union", "left", "span"),
            },
        )
        ftc = om["functionToClass"]["left_stbox_stbox"]
        self.assertEqual((ftc["class"], ftc["via"]), ("STBox", "operator"))
        # Operators never enter `methods`, where one name cannot repeat.
        for spec in om["classes"].values():
            self.assertFalse(any(m["role"] == "operator" for m in spec["methods"]))

    def test_a_reflected_operator_is_named_by_its_commutator(self):
        # Same harness as #test_an_operator_is_a_member_of_its_first_operand, with the SQL
        # signatures #attach_operators of parser/indexsearch.py states: the operator each one
        # backs and its COMMUTATOR. A commutative operation (`&` its own commutator) and one whose
        # converse is a forward member of the class (`<<` against `>>`) need no member of their
        # own; one with no commutator (`-`) is static, named as the forward member, its operands
        # in SQL order (#_reflected_by_commutator).
        def fn(name, sqlfn, args, op, commutator, *ctypes):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            f["sqlSignatures"] = [{"args": args, "ret": "tbool", "operator": {"symbol": op, "commutator": commutator}}]
            return f

        _om, ops = self._operators(
            fn("tand_tfloat_float", "tAnd", ["tfloat", "float"], "&", "&", "const Temporal *", "double"),
            fn("tand_float_tfloat", "tAnd", ["float", "tfloat"], "&", "&", "double", "const Temporal *"),
            fn("left_tfloat_float", "temporalLeft", ["tfloat", "float"], "<<", ">>", "const Temporal *", "double"),
            fn("right_tfloat_float", "temporalRight", ["tfloat", "float"], ">>", "<<", "const Temporal *", "double"),
            fn("left_float_tfloat", "temporalLeft", ["float", "tfloat"], "<<", ">>", "double", "const Temporal *"),
            fn("sub_tfloat_float", "tSub", ["tfloat", "float"], "-", None, "const Temporal *", "double"),
            fn("sub_float_tfloat", "tSub", ["float", "tfloat"], "-", None, "double", "const Temporal *"),
        )
        got = {f: (o["ooName"], o["receiver"], bool(o.get("ooExclude"))) for f, (_c, o) in ops.items()}
        self.assertEqual(got["tand_tfloat_float"], ("tAnd", "left", False))
        self.assertEqual(got["tand_float_tfloat"][2], True)
        self.assertEqual(ops["tand_float_tfloat"][1]["ooExcludeReason"], "commutative: tAnd answers it")
        self.assertEqual(got["left_float_tfloat"][2], True)
        self.assertEqual(ops["left_float_tfloat"][1]["ooExcludeReason"], "converse: right answers it")
        self.assertEqual(got["sub_tfloat_float"], ("tSub", "left", False))
        self.assertEqual(got["sub_float_tfloat"], ("tSub", "none", False))
        self.assertEqual(ops["sub_float_tfloat"][0], "TFloat")

    def test_a_lifted_operation_takes_its_sql_name(self):
        # Same harness as #test_an_operator_is_a_member_of_its_first_operand: an operator
        # whose SQL function is a temporal (t), ever (e) or always (a) operation takes the
        # name chapter 18 gives it, where its C verb (teq, everLt, alwaysEq) has other letters;
        # a reflected one takes it after its r (#_sql_named_lifted_operations).
        def fn(name, sqlfn, *ctypes):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            return f

        _om, ops = self._operators(
            fn("teq_tfloat_float", "tEqual", "const Temporal *", "double"),
            fn("ever_lt_tfloat_float", "eLessThan", "const Temporal *", "double"),
            fn("always_eq_tfloat_float", "aEqual", "const Temporal *", "double"),
            fn("add_tfloat_float", "tAdd", "const Temporal *", "double"),
            fn("left_tfloat_float", "temporalLeft", "const Temporal *", "double"),
        )
        got = {f: o["ooName"] for f, (_c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "teq_tfloat_float": "tEqual",
                "ever_lt_tfloat_float": "eLessThan",
                "always_eq_tfloat_float": "aEqual",
                "add_tfloat_float": "tAdd",
                # a SQL name with no lifted prefix keeps the operator's own name
                "left_tfloat_float": "left",
            },
        )

    def test_a_class_operation_takes_its_operation_name(self):
        # Same harness as #test_a_lifted_operation_takes_its_sql_name: an operator whose
        # SQL function is a class name and an operation (tfloatContains) takes the
        # operation, where its C verb (textcat, inter) has other letters; the name stays
        # where another operator with the same other operand already holds it
        # (#_sql_named_class_operations).
        def fn(name, sqlfn, *ctypes):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            return f

        _om, ops = self._operators(
            fn("cat_tfloat_float", "tfloatConcat", "const Temporal *", "double"),
            fn("contains_tfloat_float", "tfloatContains", "const Temporal *", "double"),
            fn("inter_tfloat_float", "tfloatContains", "const Temporal *", "double"),
            fn("cat_float_tfloat", "notaclassConcat", "double", "const Temporal *"),
        )
        got = {f: o["ooName"] for f, (_c, o) in ops.items()}
        self.assertEqual(got["cat_tfloat_float"], "concat")
        self.assertEqual(got["contains_tfloat_float"], "contains")
        # contains is held by contains_tfloat_float with the same other operand
        self.assertEqual(got["inter_tfloat_float"], "inter")
        # a prefix that names no class is not a class operation
        self.assertNotEqual(got["cat_float_tfloat"], "concat")

    def test_a_unary_operator_takes_its_one_operand(self):
        # Same harness as #test_an_operator_is_a_member_of_its_first_operand.
        _om, ops = self._operators(self._fn("tnot_tfloat", "const Temporal *"))
        cls, op = ops["tnot_tfloat"]
        self.assertEqual((cls, op["ooName"], op["receiver"]), ("TFloat", "tnot", "left"))
        self.assertNotIn("other", op)

    def test_a_conversion_from_a_base_value_is_no_operator(self):
        # The class token names what is BUILT, and the first parameter is a
        # timestamp, so the function has no receiver and stays unclassified,
        # the honest answer #test_classification asserts for add_int_int.
        om, ops = self._operators(self._fn("timestamptz_to_stbox", "TimestampTz"))
        self.assertNotIn("timestamptz_to_stbox", ops)
        self.assertIsNone(om["functionToClass"]["timestamptz_to_stbox"]["class"])

    def test_an_internal_operator_is_excluded(self):
        # The operator twin of #test_internal_api_methods_are_excluded.
        fn = self._fn("left_stbox_stbox", "const STBox *", "const STBox *")
        fn["api"] = "internal"
        _om, ops = self._operators(fn)
        self.assertTrue(ops["left_stbox_stbox"][1]["ooExclude"])

    @classmethod
    def _sql(cls, name, ctypes, *signatures, order=None):
        """A public function with typed parameters and SQL signatures, built as
        #_fn builds one."""
        fn = cls._fn(name, *ctypes)
        fn["sqlSignatures"] = [{"args": list(s)} for s in signatures]
        if order:
            fn["sqlSignatures"][-1]["sqlArgParams"] = order
        return fn

    def test_an_operator_of_a_template_is_a_member_of_its_instantiation(self):
        # Set is a template: the C parameter of both functions is a Set *, and
        # the SQL signatures say which set each is for, so each operator is a
        # member of that instantiation (#_sql_receiver_class), apart from the
        # other, as #test_an_operator_is_a_member_of_its_first_operand places one.
        _om, ops = self._operators(
            self._fn("set_num_values", "const Set *"),
            self._sql("contains_set_int", ("const Set *", "int"), ("intset", "integer")),
            self._sql("contains_set_float", ("const Set *", "double"), ("floatset", "float")),
            # Its second signature puts the set second; the receiver is still it.
            self._sql(
                "distance_set_float",
                ("const Set *", "double"),
                ("floatset", "float"),
                ("float", "floatset"),
                order=["p1", "p0"],
            ),
        )
        got = {f: (c, o.get("refinedFrom")) for f, (c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "contains_set_int": ("IntSet", "Set"),
                "contains_set_float": ("FloatSet", "Set"),
                "distance_set_float": ("FloatSet", "Set"),
            },
        )

    def test_an_operator_of_another_answer_than_its_inherited_name_takes_its_sql_name(self):
        # Same harness as #test_an_operator_is_a_member_of_its_first_operand.
        # `contains` of two temporal values answers a bool, the containment of
        # their times (spanContains); `contains` of two temporal JSONB values
        # answers a temporal boolean, the containment of their values
        # (tjsonbContains), so it takes its SQL name (#_sql_named_operators).
        # `contains` of two temporal numbers answers a bool too, the same
        # operation on another class, and keeps the shared name.
        def op(name, ret, sqlfn):
            fn = self._fn(name, "const Temporal *", "const Temporal *")
            fn["returnType"] = {"c": ret, "canonical": ret}
            fn["sqlfn"] = sqlfn
            return fn

        _om, ops = self._operators(
            self._fn("temporal_num_instants", "const Temporal *"),
            self._fn("tjsonb_start_value", "const Temporal *"),
            self._fn("tnumber_integral", "const Temporal *"),
            op("contains_temporal_temporal", "bool", "spanContains"),
            op("contains_tjsonb_tjsonb", "Temporal *", "tjsonbContains"),
            op("contains_tnumber_tnumber", "bool", "tboxContains"),
        )
        got = {f: (c, o["ooName"]) for f, (c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "contains_temporal_temporal": ("Temporal", "contains"),
                "contains_tjsonb_tjsonb": ("TJsonb", "tjsonbContains"),
                "contains_tnumber_tnumber": ("TNumber", "contains"),
            },
        )

    def test_an_operator_of_another_answer_than_a_method_of_its_class_takes_its_sql_name(self):
        # Same harness as #test_an_operator_of_another_answer_than_its_inherited_name_takes_its_sql_name.
        # `concat` and `contains` of two JSONB values are methods of Jsonb
        # answering a JSONB value and a bool; with a temporal JSONB value they
        # answer a temporal JSONB value and a temporal boolean, so they take
        # their SQL names (#_sql_named_operators). `contained` of a JSONB value
        # in a JSONB set answers a bool, as the method does, and keeps the
        # shared name.
        def fn(name, ret, sqlfn, *ctypes):
            f = self._fn(name, *ctypes)
            f["returnType"] = {"c": ret, "canonical": ret}
            f["sqlfn"] = sqlfn
            return f

        _om, ops = self._operators(
            fn("jsonb_concat", "Jsonb *", "jsonbConcat", "const Jsonb *", "const Jsonb *"),
            fn("jsonb_contains", "bool", "jsonbContains", "const Jsonb *", "const Jsonb *"),
            fn("jsonb_contained", "bool", "jsonbContained", "const Jsonb *", "const Jsonb *"),
            fn("tjsonb_start_value", "Jsonb *", "startValue", "const Temporal *"),
            fn("concat_jsonb_tjsonb", "Temporal *", "tConcat", "const Jsonb *", "const Temporal *"),
            fn("contains_jsonb_tjsonb", "Temporal *", "tjsonbContains", "const Jsonb *", "const Temporal *"),
            fn("contained_jsonb_set", "bool", "setContained", "const Jsonb *", "const Set *"),
        )
        got = {f: (c, o["ooName"]) for f, (c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "concat_jsonb_tjsonb": ("Jsonb", "tConcat"),
                "contains_jsonb_tjsonb": ("Jsonb", "tjsonbContains"),
                "contained_jsonb_set": ("Jsonb", "contained"),
            },
        )

    def test_an_operator_of_another_answer_than_the_operator_of_its_class_takes_its_sql_name(self):
        # Same harness as #test_an_operator_of_another_answer_than_a_method_of_its_class_takes_its_sql_name,
        # over two operators of Jsonb: `contains_jsonb_jsonb` is the one SQL names
        # after the class (`jsonbContains`) and keeps `contains`;
        # `contains_jsonb_tjsonb` answers a temporal boolean and takes its SQL name.
        def fn(name, ret, sqlfn, *ctypes):
            f = self._fn(name, *ctypes)
            f["returnType"] = {"c": ret, "canonical": ret}
            f["sqlfn"] = sqlfn
            return f

        _om, ops = self._operators(
            fn("jsonb_hash", "uint32", "jsonbHash", "const Jsonb *"),
            fn("tjsonb_start_value", "Jsonb *", "startValue", "const Temporal *"),
            fn("contains_jsonb_jsonb", "bool", "jsonbContains", "const Jsonb *", "const Jsonb *"),
            fn("contained_jsonb_jsonb", "bool", "jsonbContained", "const Jsonb *", "const Jsonb *"),
            fn("contains_jsonb_tjsonb", "Temporal *", "tjsonbContains", "const Jsonb *", "const Temporal *"),
            fn("contained_jsonb_tjsonb", "Temporal *", "tjsonbContained", "const Jsonb *", "const Temporal *"),
            fn("contained_jsonb_set", "bool", "setContained", "const Jsonb *", "const Set *"),
        )
        got = {f: (c, o["ooName"]) for f, (c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "contains_jsonb_jsonb": ("Jsonb", "contains"),
                "contained_jsonb_jsonb": ("Jsonb", "contained"),
                "contains_jsonb_tjsonb": ("Jsonb", "tjsonbContains"),
                "contained_jsonb_tjsonb": ("Jsonb", "tjsonbContained"),
                "contained_jsonb_set": ("Jsonb", "contained"),
            },
        )

    def test_a_point_operand_is_a_geometry_where_a_type_follows_it(self):
        # Same harness as #test_an_operator_is_a_member_of_its_first_operand;
        # `geo_srid` states the C type of Geo. MEOS spells a geometry operand
        # `point` where the operation takes a point (#_POINT_TOKEN), so the
        # bearings from a point are members of Geo; `line_point_n` takes a
        # geometry and a number, no type follows `point`, and it stays
        # unclassified.
        om, ops = self._operators(
            self._fn("geo_srid", "const GSERIALIZED *"),
            self._fn("tpoint_length", "const Temporal *"),
            self._fn("bearing_point_tpoint", "const GSERIALIZED *", "const Temporal *"),
            self._fn("bearing_point_point", "const GSERIALIZED *", "const GSERIALIZED *", "double *"),
            self._fn("line_point_n", "const GSERIALIZED *", "int"),
        )
        got = {f: (c, o["ooName"], o["receiver"], o.get("other")) for f, (c, o) in ops.items()}
        self.assertEqual(
            got,
            {
                "bearing_point_tpoint": ("Geo", "bearing", "left", "tpoint"),
                "bearing_point_point": ("Geo", "bearing", "left", "point"),
            },
        )
        self.assertIsNone(om["functionToClass"]["line_point_n"]["class"])

    def test_an_operator_over_every_instantiation_stays_on_the_template(self):
        # Same harness as #test_an_operator_of_a_template_is_a_member_of_its_instantiation.
        _om, ops = self._operators(
            self._sql(
                "contains_span_span",
                ("const Span *", "const Span *"),
                ("intspan", "intspan"),
                ("floatspan", "floatspan"),
            )
        )
        cls, op = ops["contains_span_span"]
        self.assertEqual(cls, "Span")
        self.assertNotIn("refinedFrom", op)

    def test_instantiations_sharing_a_class_below_the_template_name_it(self):
        # Same harness as #test_an_operator_of_a_template_is_a_member_of_its_instantiation;
        # geomset and geogset are both GeoSet, which is below Set.
        _om, ops = self._operators(
            self._fn("set_num_values", "const Set *"),
            self._sql(
                "contains_set_geo",
                ("const Set *", "const GSERIALIZED *"),
                ("geomset", "geometry"),
                ("geogset", "geography"),
            ),
        )
        self.assertEqual(ops["contains_set_geo"][0], "GeoSet")

    def test_a_composition_is_no_instantiation_of_the_function_it_calls(self):
        # Same harness as #test_an_operator_of_a_template_is_a_member_of_its_instantiation.
        # The signature of the temporal pose moves to the compositions once the model is
        # built (#attach_wrapper_compositions), and its pair goes with it.
        geo = ("const Temporal *", "const GSERIALIZED *")
        fn = self._sql(
            "eintersects_tgeo_geo", geo, ("tgeometry", "geometry"), ("tgeompoint", "geometry"), ("tpose", "geometry")
        )
        om, ops = self._operators(self._fn("tgeo_centroid", "const Temporal *"), fn)
        entry = ops["eintersects_tgeo_geo"][1]
        self.assertIn({"receiverClass": "TPose", "otherClass": "Geometry"}, entry["instantiations"])
        fn["sqlSignatures"].pop()
        idl = {"functions": [fn], "objectModel": om, "compositions": [{"call": "eintersects_tgeo_geo"}]}
        self.assertEqual(narrow_operators(idl), 1)
        self.assertEqual(
            entry["instantiations"],
            [
                {"receiverClass": "TGeomPoint", "otherClass": "Geometry"},
                {"receiverClass": "TGeometry", "otherClass": "Geometry"},
            ],
        )
        self.assertEqual(narrow_operators(idl), 0)

    def test_a_type_modifier_names_the_same_instantiation(self):
        # Same harness as #test_an_operator_of_a_template_is_a_member_of_its_instantiation;
        # `geometry(Point)` is the geometry type with a modifier.
        _om, ops = self._operators(
            self._fn("geo_srid", "const GSERIALIZED *"),
            self._sql("teq_geo_tfloat", ("const GSERIALIZED *", "const Temporal *"), ("geometry(Point)", "tfloat")),
        )
        self.assertEqual(ops["teq_geo_tfloat"][0], "Geometry")

    def _made(self, *fns):
        """The model over `fns` beside a receiver-role method per class, as
        #_operators attaches its cases; answers each from-base constructor's
        (class, entry)."""
        idl = attach_object_model(
            {"functions": [self._fn("tbox_xmin", "const TBox *"), self._fn("set_num_values", "const Set *"), *fns]},
            MODEL,
            None,
        )
        om = idl["objectModel"]
        return om, {
            m["function"]: (cls, m)
            for cls, spec in om["classes"].items()
            for m in spec["methods"]
            if m.get("scope") == "fromBase"
        }

    def test_a_constructor_from_a_base_value_is_named_from_it(self):
        # #_classify_from_base: `<base>_to_<type>` answering a value of the class.
        def made(name, ret, *ctypes):
            fn = self._fn(name, *ctypes)
            fn["returnType"] = {"c": ret}
            return fn

        om, got = self._made(
            made("float_to_tbox", "TBox *", "double"),
            made("float_timestamptz_to_tbox", "TBox *", "double", "TimestampTz"),
            made("h3_cell_to_children", "Set *", "uint64_t", "int"),
        )
        self.assertEqual(
            {f: (c, m["ooName"], m["role"]) for f, (c, m) in got.items()},
            {
                "float_to_tbox": ("TBox", "fromFloat", "constructor"),
                "float_timestamptz_to_tbox": ("TBox", "fromFloatTimestamptz", "constructor"),
            },
        )
        # The last token of h3_cell_to_children is no class.
        self.assertIsNone(om["functionToClass"]["h3_cell_to_children"]["class"])

    def test_the_longer_form_of_a_constructor_is_named_with_its_parameter(self):
        # Same harness as #test_a_constructor_from_a_base_value_is_named_from_it:
        # `<base>_to_<type>_<param>` is the longer form, the name of the
        # parameter it adds after the type; a suffix naming no parameter is none.
        def made(name, ret, *params):
            fn = {
                "name": name,
                "api": "public",
                "returnType": {"c": ret},
                "params": [{"name": n, "cType": c} for n, c in params],
            }
            return fn

        om, got = self._made(
            made("float_to_tbox", "TBox *", ("d", "double")),
            made("float_to_tbox_width", "TBox *", ("d", "double"), ("width", "double")),
            made("float_to_tbox_other", "TBox *", ("d", "double"), ("width", "double")),
        )
        self.assertEqual(
            {f: (c, m["ooName"]) for f, (c, m) in got.items()},
            {"float_to_tbox": ("TBox", "fromFloat"), "float_to_tbox_width": ("TBox", "fromFloatWidth")},
        )
        self.assertIsNone(om["functionToClass"]["float_to_tbox_other"]["class"])

    def test_a_member_of_a_leafs_box_is_named_with_its_value_type(self):
        # The algebra's bbox relation (TNumber -> TBox) makes tintbox_ and
        # tfloatbox_ prefixes of TBox (#_candidates), the member named with the
        # leaf's value type (#_value_box_suffix), as
        # #test_classification checks a prefix.
        idl = attach_object_model(
            {
                "functions": [
                    self._fn("tbox_xmin", "const TBox *"),
                    self._fn("tintbox_expand", "const TBox *", "int"),
                    self._fn("tfloatbox_expand", "const TBox *", "double"),
                    self._fn("tfloatbox_shift_scale", "const TBox *", "double", "double", "bool", "bool"),
                    self._fn("tbigintbox_expand", "const TBox *", "int64"),
                ]
            },
            MODEL,
            None,
        )
        om = idl["objectModel"]
        names = {m["function"]: m["ooName"] for m in om["classes"]["TBox"]["methods"]}
        self.assertEqual(
            {k: v for k, v in names.items() if "box_" in k and not k.startswith("tbox_")},
            {
                "tintbox_expand": "expandInt",
                "tfloatbox_expand": "expandFloat",
                "tfloatbox_shift_scale": "shiftScaleFloat",
                # the SQL name of the type with one capital, as in every member name,
                # never the class TBigInt's spelling
                "tbigintbox_expand": "expandBigint",
            },
        )
        self.assertEqual(om["functionToClass"]["tintbox_expand"]["class"], "TBox")

    def test_a_member_takes_the_word_boundaries_of_its_sql_name(self):
        # As #test_a_member_of_a_leafs_box_is_named_with_its_value_type attaches
        # its cases: a C name writing two words as one gives them as one
        # (`stbox_hasx`), and the member takes the SQL name's spelling of the same
        # letters (#_sql_spelled_oonames); a first word of capitals keeps them, and
        # a name the SQL name does not end with keeps the derived one.
        def fn(name, sqlfn, *ctypes):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            return f

        idl = attach_object_model(
            {
                "functions": [
                    fn("stbox_hasx", "hasX", "const STBox *"),
                    fn("stbox_isgeodetic", "isGeodetic", "const STBox *"),
                    fn("stbox_srid", "SRID", "const STBox *"),
                    fn("stbox_xmin", "xMin", "const STBox *"),
                    fn("stbox_area", "stboxSpatialArea", "const STBox *"),
                ]
            },
            MODEL,
            None,
        )
        names = {m["function"]: m["ooName"] for m in idl["objectModel"]["classes"]["STBox"]["methods"]}
        self.assertEqual(
            names,
            {
                "stbox_hasx": "hasX",
                "stbox_isgeodetic": "isGeodetic",
                "stbox_srid": "SRID",
                "stbox_xmin": "xMin",
                "stbox_area": "area",
            },
        )

    def test_a_method_of_another_operation_than_its_inherited_name_takes_its_sql_name(self):
        # As #test_a_restriction_takes_its_sql_name attaches its cases: SQL names
        # `tjsonb_insert` after its class and `temporal_insert` by the operation
        # alone, two operations, so the first is `tjsonbInsert`. `jsonb_insert`
        # inherits no `insert` and keeps it, and `tjsonb_update`, whose SQL name is
        # that of the inherited `update`, keeps the shared name.
        def fn(name, sqlfn, *ctypes):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            return f

        om = attach_object_model(
            {
                "functions": [
                    fn("temporal_insert", "insert", "const Temporal *", "const Temporal *", "bool"),
                    fn("temporal_update", "update", "const Temporal *", "const Temporal *", "bool"),
                    fn("tjsonb_insert", "tjsonbInsert", "const Temporal *", "const Set *", "const Jsonb *"),
                    fn("tjsonb_update", "update", "const Temporal *", "const Temporal *"),
                    fn("jsonb_insert", "jsonbInsert", "const Jsonb *", "const Set *", "const Jsonb *"),
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        got = {m["function"]: (c, m["ooName"]) for c, s in om["classes"].items() for m in s.get("methods", [])}
        self.assertEqual(
            got,
            {
                "temporal_insert": ("Temporal", "insert"),
                "temporal_update": ("Temporal", "update"),
                "tjsonb_insert": ("TJsonb", "tjsonbInsert"),
                "tjsonb_update": ("TJsonb", "update"),
                "jsonb_insert": ("Jsonb", "insert"),
            },
        )

    def test_a_restriction_takes_its_sql_name(self):
        # As #test_a_member_takes_the_word_boundaries_of_its_sql_name attaches its
        # cases: a restriction takes the one SQL name its function deploys
        # (atGeometry, not the atGeom of its C name). A function serving several
        # SQL names, a function of the internal API, two restrictions of one class
        # under one SQL name (atTime) and a member of another role (getTime) keep
        # the name they have (#_sql_named_restrictions).
        def fn(name, sqlfn, *ctypes, sigs=None, api="public"):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            f["api"] = api
            if sigs is not None:
                f["sqlSignatures"] = sigs
            return f

        def sig(name):
            return {"sqlName": name, "args": ["tpose", "poseset"], "ret": "tpose"}

        idl = attach_object_model(
            {
                "functions": [
                    fn("tgeo_at_geom", "atGeometry", "const Temporal *", "const GSERIALIZED *"),
                    fn("tgeo_minus_geom", "minusGeometry", "const Temporal *", "const GSERIALIZED *"),
                    fn("tpose_at_pose", "atValue", "const Temporal *", "const Pose *"),
                    fn("temporal_time", "getTime", "const Temporal *"),
                    fn("temporal_at_tstzset", "atTime", "const Temporal *", "const Set *"),
                    fn("temporal_at_tstzspan", "atTime", "const Temporal *", "const Span *"),
                    fn(
                        "tpose_at_poseset",
                        "atValues",
                        "const Temporal *",
                        "const Set *",
                        sigs=[sig("atValues"), sig("minusValues")],
                    ),
                    fn(
                        "temporal_value_at_timestamptz",
                        "valueAtTimestamp",
                        "const Temporal *",
                        "TimestampTz",
                        api="internal",
                    ),
                ]
            },
            MODEL,
            None,
        )
        names = {
            m["function"]: (m["role"], m["ooName"])
            for spec in idl["objectModel"]["classes"].values()
            for m in spec.get("methods", [])
        }
        self.assertEqual(names["tgeo_at_geom"], ("restriction", "atGeometry"))
        self.assertEqual(names["tgeo_minus_geom"], ("restriction", "minusGeometry"))
        self.assertEqual(names["tpose_at_pose"], ("restriction", "atValue"))
        self.assertEqual(names["tpose_at_poseset"], ("restriction", "atPoseset"))
        # a member of another role keeps its name, whatever its SQL name
        self.assertEqual(names["temporal_time"][1], "time")
        self.assertEqual(names["temporal_value_at_timestamptz"], ("restriction", "valueAtTimestamptz"))
        self.assertEqual(names["temporal_at_tstzset"], ("restriction", "atTstzset"))

    def test_a_type_in_a_member_name_keeps_the_spelling_of_its_sql_type(self):
        # As #test_a_member_takes_the_word_boundaries_of_its_sql_name attaches its
        # cases: a SQL type the member names is one word, as its SQL type name is
        # spelled (h3index), though the SQL function writes its class name
        # (geoToH3IndexSet); a word that only contains a type name (geopose holds
        # pose) takes the SQL spelling (#_sql_spelled_oonames).
        def fn(name, sqlfn, sig, *ctypes):
            f = self._fn(name, *ctypes)
            f["sqlfn"] = sqlfn
            f["sqlSignatures"] = [sig]
            return f

        idl = attach_object_model(
            {
                "functions": [
                    fn(
                        "geo_to_h3index_set",
                        "geoToH3IndexSet",
                        {"args": ["geometry", "integer"], "ret": "h3indexset"},
                        "const GSERIALIZED *",
                        "int",
                    ),
                    fn("h3index_out", "asText", {"args": ["h3index"], "ret": "text"}, "uint64_t"),
                    fn("pose_as_geopose", "asGeoPose", {"args": ["pose"], "ret": "text"}, "const Pose *"),
                ]
            },
            MODEL,
            None,
        )
        names = {
            m["function"]: m["ooName"]
            for spec in idl["objectModel"]["classes"].values()
            for m in spec.get("methods", [])
            if m["function"] != "h3index_out"
        }
        self.assertEqual(names, {"geo_to_h3index_set": "toH3indexSet", "pose_as_geopose": "asGeoPose"})

    def test_the_statistics_of_a_band_are_a_class_of_their_own(self):
        # As #test_the_ever_and_always_forms_of_a_member_stand_beside_it: the record
        # raster_summary_stats answers is the class BandStats, whose accessors are
        # its members named by what they read.
        idl = attach_object_model(
            {
                "functions": [
                    self._fn("bandstats_count", "const BandStats *"),
                    self._fn("bandstats_mean", "const BandStats *", "double *"),
                ]
            },
            MODEL,
            None,
        )
        om = idl["objectModel"]
        names = {m["function"]: m["ooName"] for m in om["classes"]["BandStats"]["methods"]}
        self.assertEqual(names, {"bandstats_count": "count", "bandstats_mean": "mean"})
        self.assertEqual(om["functionToClass"]["bandstats_mean"]["class"], "BandStats")

    def test_the_ever_and_always_forms_of_a_member_stand_beside_it(self):
        # As #test_a_member_of_a_leafs_box_is_named_with_its_value_type, for the
        # e<prefix> and a<prefix> forms #_candidates derives: eraster_value is the
        # ever form of raster_value, a member of Raster named with its letter.
        idl = attach_object_model(
            {
                "functions": [
                    self._fn("raster_value", "const Temporal *", "const Raster *", "int"),
                    self._fn("eraster_value", "const Temporal *", "const Raster *", "int", "const Span *"),
                    self._fn("araster_tile_value", "const Temporal *", "const Raquet *", "const Span *"),
                ]
            },
            MODEL,
            None,
        )
        om = idl["objectModel"]
        names = {m["function"]: m["ooName"] for m in om["classes"]["Raster"]["methods"]}
        self.assertEqual(
            names, {"raster_value": "value", "eraster_value": "eValue", "araster_tile_value": "aTileValue"}
        )
        self.assertEqual(om["functionToClass"]["eraster_value"]["class"], "Raster")

    def test_a_constructor_whose_first_token_is_no_class_is_no_operator(self):
        # Same harness as #test_a_constructor_from_a_base_value_is_named_from_it.
        # numspan_tstzspan_to_tbox takes two Span *, and the operator pass reads
        # `numspan` as a verb and `tstzspan` as the receiver's class; the
        # constructor pass runs first and makes it TBox.fromNumspanTstzspan.
        fn = self._fn("numspan_tstzspan_to_tbox", "const Span *", "const Span *")
        fn["returnType"] = {"c": "TBox *"}
        om, got = self._made(self._fn("tstzspan_lower", "const Span *"), fn)
        self.assertEqual(
            (got["numspan_tstzspan_to_tbox"][0], got["numspan_tstzspan_to_tbox"][1]["ooName"]),
            ("TBox", "fromNumspanTstzspan"),
        )
        self.assertEqual(om["functionToClass"]["numspan_tstzspan_to_tbox"]["via"], "fromBase")

    def test_a_constructor_built_of_all_its_arguments_is_its_types(self):
        # Same harness as #test_a_constructor_whose_first_token_is_no_class_is_no_operator.
        # cbuffer_timestamptz_to_stbox names one type token per parameter and its SQL
        # function stbox(cbuffer, timestamptz) is named after the type it returns, so it
        # is STBox.fromCbufferTimestamptz, as int_timestamptz_to_tbox is
        # TBox.fromIntTimestamptz, though `cbuffer` is a class prefix
        # (#_built_of_its_arguments). cbuffer_to_tbox, taking a parameter beside the
        # buffer it names alone, and cbuffer_to_stbox, a cast, stay the buffer's.
        def made(name, ret, ctypes, *sigs):
            fn = self._sql(name, ctypes, *sigs)
            fn["returnType"] = {"c": ret}
            fn["sqlfn"] = sigs[0][-1] if sigs else None
            for s in fn["sqlSignatures"]:
                s["ret"] = s["args"].pop()
            return fn

        om, got = self._made(
            self._fn("stbox_xmin", "const STBox *"),
            self._fn("cbuffer_radius", "const Cbuffer *"),
            made(
                "cbuffer_timestamptz_to_stbox",
                "STBox *",
                ("const Cbuffer *", "TimestampTz"),
                ("cbuffer", "timestamptz", "stbox"),
            ),
            made("int_timestamptz_to_tbox", "TBox *", ("int", "TimestampTz"), ("integer", "timestamptz", "tbox")),
            made("cbuffer_to_tbox", "TBox *", ("const Cbuffer *", "double"), ("cbuffer", "float", "tbox")),
            made("cbuffer_to_stbox", "STBox *", ("const Cbuffer *",), ("cbuffer", "stbox")),
        )
        self.assertEqual(
            {f: (c, m["ooName"], m["role"]) for f, (c, m) in got.items()},
            {
                "cbuffer_timestamptz_to_stbox": ("STBox", "fromCbufferTimestamptz", "constructor"),
                "int_timestamptz_to_tbox": ("TBox", "fromIntTimestamptz", "constructor"),
            },
        )
        ftc = om["functionToClass"]
        self.assertEqual((ftc["cbuffer_to_tbox"]["class"], ftc["cbuffer_to_stbox"]["class"]), ("CBuffer", "CBuffer"))

    def test_a_constructor_of_a_template_builds_its_instantiation(self):
        # Same harness as #test_a_constructor_from_a_base_value_is_named_from_it;
        # the SQL return type says which set int_to_set builds (#_sql_return_class).
        fn = self._fn("int_to_set", "int")
        fn["returnType"] = {"c": "Set *"}
        fn["sqlSignatures"] = [{"args": ["integer"], "ret": "intset"}]
        _om, got = self._made(fn)
        cls, m = got["int_to_set"]
        self.assertEqual((cls, m["ooName"], m["refinedFrom"]), ("IntSet", "fromInt", "Set"))

    def test_a_member_answering_its_receivers_type_says_so(self):
        # #_answers_receiver: every SQL signature answers its receiver's type,
        # where the C return names the template; built as #_operators builds its.
        expand = self._fn("span_expand", "const Span *", "int")
        expand["returnType"] = {"c": "Span *"}
        expand["sqlSignatures"] = [
            {"args": ["intspan", "integer"], "ret": "intspan"},
            {"args": ["floatspan", "float"], "ret": "floatspan"},
        ]
        width = self._fn("span_width", "const Span *")
        width["returnType"] = {"c": "double"}
        width["sqlSignatures"] = [{"args": ["floatspan"], "ret": "float"}]
        idl = attach_object_model({"functions": [self._fn("span_lower", "const Span *"), expand, width]}, MODEL, None)
        meths = {m["function"]: m for m in idl["objectModel"]["classes"]["Span"]["methods"]}
        self.assertTrue(meths["span_expand"].get("answersReceiver"))
        self.assertNotIn("answersReceiver", meths["span_width"])

    def test_a_member_answering_another_template_states_what_each_receiver_gets(self):
        # #_sql_return_instantiations, beside #test_a_member_answering_its_receivers_type_says_so:
        # span(intspanset) answers an intspan, span(floatspanset) a floatspan.
        span = self._fn("spanset_span", "const SpanSet *")
        span["returnType"] = {"c": "Span *"}
        span["sqlSignatures"] = [
            {"args": ["intspanset"], "ret": "intspan"},
            {"args": ["floatspanset"], "ret": "floatspan"},
        ]
        width = self._fn("spanset_width", "const SpanSet *")
        width["returnType"] = {"c": "double"}
        width["sqlSignatures"] = [{"args": ["floatspanset"], "ret": "float"}]
        idl = attach_object_model(
            {"functions": [self._fn("spanset_lower", "const SpanSet *"), span, width]}, MODEL, None
        )
        meths = {m["function"]: m for m in idl["objectModel"]["classes"]["SpanSet"]["methods"]}
        self.assertEqual(
            meths["spanset_span"]["returnInstantiations"],
            [
                {"receiverClass": "FloatSpanSet", "returnClass": "FloatSpan"},
                {"receiverClass": "IntSpanSet", "returnClass": "IntSpan"},
            ],
        )
        self.assertNotIn("returnInstantiations", meths["spanset_width"])

    def test_the_other_operand_is_instantiated_too(self):
        # Same harness as #test_an_operator_of_a_template_is_a_member_of_its_instantiation;
        # #_sql_other_class names the nearest class common to the other
        # operand's SQL types, so two Temporal * arguments for different
        # classes are told apart.
        _om, ops = self._operators(
            self._fn("geo_srid", "const GSERIALIZED *"),
            self._sql(
                "acontains_geo_tgeo",
                ("const GSERIALIZED *", "const Temporal *"),
                ("geometry", "tgeometry"),
                ("geometry", "tgeompoint"),
            ),
            self._sql("acontains_geo_tcbuffer", ("const GSERIALIZED *", "const Temporal *"), ("geometry", "tcbuffer")),
        )
        self.assertEqual(ops["acontains_geo_tgeo"][1]["otherClass"], "TGeo")
        self.assertEqual(ops["acontains_geo_tcbuffer"][1]["otherClass"], "TCBuffer")

    def test_an_operator_without_sql_names_its_other_operand_by_its_token(self):
        # Same harness as #test_the_other_operand_is_instantiated_too, for an
        # operator MEOS declares and SQL does not: #_token_other_class reads the
        # class from the other operand's type token, as the receiver is read.
        _om, ops = self._operators(
            self._fn("tcbuffer_start_value", "const Temporal *"),
            self._fn("mindistance_tcbuffer_tcbuffer", "const Temporal *", "const Temporal *", "double"),
            # A base-value token names no class, so the entry states none.
            self._fn("ever_eq_tfloat_float", "const Temporal *", "double"),
        )
        self.assertEqual(ops["mindistance_tcbuffer_tcbuffer"][0], "TCBuffer")
        self.assertEqual(ops["mindistance_tcbuffer_tcbuffer"][1]["otherClass"], "TCBuffer")
        self.assertNotIn("otherClass", ops["ever_eq_tfloat_float"][1])

    def test_the_operand_pairs_of_several_instantiations_are_stated(self):
        # Same harness as #test_the_other_operand_is_instantiated_too; each
        # signature pairs a temporal number with its own span type, which the
        # nearest common classes TNumber and Span do not say
        # (#_sql_instantiations).
        _om, ops = self._operators(
            self._fn("tnumber_integral", "const Temporal *"),
            self._sql(
                "contains_tnumber_numspan",
                ("const Temporal *", "const Span *"),
                ("tint", "intspan"),
                ("tbigint", "bigintspan"),
                ("tfloat", "floatspan"),
            ),
            # One signature is one pair, which the entry already states.
            self._fn("set_num_values", "const Set *"),
            self._sql("contains_set_int", ("const Set *", "int"), ("intset", "integer")),
        )
        cls, op = ops["contains_tnumber_numspan"]
        self.assertEqual((cls, op["otherClass"]), ("TNumber", "Span"))
        self.assertEqual(
            op["instantiations"],
            [
                {"receiverClass": "TBigInt", "otherClass": "BigIntSpan"},
                {"receiverClass": "TFloat", "otherClass": "FloatSpan"},
                {"receiverClass": "TInt", "otherClass": "IntSpan"},
            ],
        )
        self.assertNotIn("instantiations", ops["contains_set_int"][1])

    def test_a_pair_its_signature_names_another_operation_states_that_name(self):
        # Same harness as #test_the_operand_pairs_of_several_instantiations_are_stated;
        # left_span_span is spanLeft over the number spans and spanBefore over the time
        # spans, so the TsTzSpan pair is named before, read as the operator's own name
        # is read from its sqlfn (#_sql_named_instantiations).
        def fn(name, sqlfn, ctypes, *signatures):
            f = self._sql(name, ctypes, *[s for _n, s in signatures])
            f["sqlfn"] = sqlfn
            for sig, (sqlname, _s) in zip(f["sqlSignatures"], signatures, strict=False):
                if sqlname != sqlfn:
                    sig["sqlName"] = sqlname
            return f

        _om, ops = self._operators(
            fn(
                "left_span_span",
                "spanLeft",
                ("const Span *", "const Span *"),
                ("spanLeft", ("intspan", "intspan")),
                ("spanLeft", ("floatspan", "floatspan")),
                ("spanBefore", ("tstzspan", "tstzspan")),
            ),
            # One pair, named by its signature, is stated for its name.
            fn(
                "left_span_tstzspan",
                "spanLeft",
                ("const Span *", "const Span *"),
                ("spanBefore", ("tstzspan", "tstzspan")),
                ("spanBefore", ("tstzspan", "tstzspan")),
            ),
            # Two operations over one pair are no name of the pair.
            fn(
                "ea_contains_span_span",
                "eContains",
                ("const Span *", "const Span *"),
                ("eContains", ("intspan", "intspan")),
                ("aContains", ("intspan", "intspan")),
            ),
        )
        cls, op = ops["left_span_span"]
        self.assertEqual((cls, op["ooName"]), ("Span", "left"))
        self.assertEqual(
            op["instantiations"],
            [
                {"receiverClass": "FloatSpan", "otherClass": "FloatSpan"},
                {"receiverClass": "IntSpan", "otherClass": "IntSpan"},
                {"receiverClass": "TsTzSpan", "otherClass": "TsTzSpan", "ooName": "before"},
            ],
        )
        self.assertEqual(
            ops["left_span_tstzspan"][1]["instantiations"],
            [{"receiverClass": "TsTzSpan", "otherClass": "TsTzSpan", "ooName": "before"}],
        )
        self.assertNotIn("instantiations", ops["ea_contains_span_span"][1])

    def test_internal_api_methods_are_excluded(self):
        # A function the catalog marks internal is classified to its class (so
        # the reverse index stays complete) but flagged ooExclude, so a binding
        # generating from classes[*].methods keeps only the public surface.
        idl = attach_object_model(
            {
                "functions": [
                    {"name": "temporal_num_instants", "api": "public"},
                    {"name": "temporal_inst_n", "api": "internal"},
                ]
            },
            MODEL,
            None,
        )
        meths = {m["backing"]: m for m in idl["objectModel"]["classes"]["Temporal"]["methods"]}
        self.assertNotIn("ooExclude", meths["temporal_num_instants"])
        self.assertTrue(meths["temporal_inst_n"].get("ooExclude"))

    def test_ooname_drops_the_prefix_the_classifier_matched(self):
        # A class reached by a prefix that is not its lower-cased name —
        # `geom_*` for Geometry, `geog_*` for Geography — otherwise keeps that
        # prefix in the member name, so the method reads `geometry.geomBuffer()`.
        om = attach_object_model(
            {
                "functions": [
                    {"name": "geom_from_hexewkb"},
                    {"name": "geog_from_hexewkb"},
                    {"name": "geoset_start_value"},
                    {"name": "set_set_subspan"},
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        names = {m["function"]: m["ooName"] for s in om["classes"].values() for m in s["methods"]}
        self.assertEqual(names["geom_from_hexewkb"], "fromHexEWKB")
        self.assertEqual(names["geog_from_hexewkb"], "fromHexEWKB")
        self.assertEqual(names["geoset_start_value"], "startValue")
        # One token is dropped, not every repetition of it.
        self.assertEqual(names["set_set_subspan"], "setSubspan")

    def test_an_acronym_is_spelled_as_the_sql_names_spell_it(self):
        # Each format token takes the spelling of MobilityDB's SQL names
        # (asHexWKB, asHexEWKB, asEWKB, asEWKT, asMFJSON, asGeoJSON), the
        # class and member read as in
        # #test_ooname_drops_the_prefix_the_classifier_matched.
        om = attach_object_model(
            {
                "functions": [
                    {"name": n}
                    for n in (
                        "temporal_as_hexwkb",
                        "tspatial_as_hexewkb",
                        "tspatial_as_ewkb",
                        "temporal_as_wkb",
                        "tspatial_as_ewkt",
                        "temporal_as_mfjson",
                        "geo_as_geojson",
                        "geom_from_geojson",
                        "tspatial_set_srid",
                        "tpoint_as_mvtgeom",
                    )
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        names = {m["function"]: m["ooName"] for s in om["classes"].values() for m in s["methods"]}
        self.assertEqual(names["temporal_as_hexwkb"], "asHexWKB")
        self.assertEqual(names["tspatial_as_hexewkb"], "asHexEWKB")
        self.assertEqual(names["tspatial_as_ewkb"], "asEWKB")
        self.assertEqual(names["temporal_as_wkb"], "asBinary")
        self.assertEqual(names["tspatial_as_ewkt"], "asEWKT")
        self.assertEqual(names["temporal_as_mfjson"], "asMFJSON")
        self.assertEqual(names["geo_as_geojson"], "asGeoJSON")
        self.assertEqual(names["geom_from_geojson"], "fromGeoJSON")
        self.assertEqual(names["tspatial_set_srid"], "setSRID")
        self.assertEqual(names["tpoint_as_mvtgeom"], "asMVTGeom")

    def test_the_spatial_sets_carry_their_own_functions(self):
        # `spatialset_*` takes every set spatialset_type admits and `geoset_*`
        # those geoset_type admits, so each is a method of the class standing
        # for those sets, and a geometry or geography set reaches both through
        # its ancestors, as a temporal geometry reaches `tspatial_*`; the class
        # and member read as in #test_ooname_drops_the_prefix_the_classifier_matched.
        om = attach_object_model(
            {
                "functions": [
                    {"name": n, "api": "public", "params": [{"name": "s", "cType": "const Set *"}]}
                    for n in (
                        "spatialset_as_text",
                        "spatialset_as_ewkt",
                        "spatialset_srid",
                        "geoset_start_value",
                        "set_as_wkb",
                    )
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        owner = {m["function"]: (cls, m["ooName"]) for cls, s in om["classes"].items() for m in s["methods"]}
        self.assertEqual(owner["spatialset_as_text"], ("SpatialSet", "asText"))
        self.assertEqual(owner["spatialset_as_ewkt"], ("SpatialSet", "asEWKT"))
        self.assertEqual(owner["spatialset_srid"], ("SpatialSet", "SRID"))
        self.assertEqual(owner["geoset_start_value"], ("GeoSet", "startValue"))
        self.assertEqual(owner["set_as_wkb"], ("Set", "asBinary"))
        nodes = om["companions"]["Collection"]["nodes"]
        self.assertEqual(nodes["GeomSet"]["ancestors"], ["GeoSet", "SpatialSet", "Set", "Collection"])
        self.assertEqual(nodes["GeogSet"]["ancestors"], ["GeoSet", "SpatialSet", "Set", "Collection"])
        for leaf in ("NPointSet", "PoseSet", "CBufferSet"):
            self.assertEqual(nodes[leaf]["parent"], "SpatialSet")
        self.assertEqual(
            sorted(nodes["SpatialSet"]["children"]),
            [
                "CBufferSet",
                "GeoSet",
                "H3IndexSet",
                "NPointSet",
                "PCPatchSet",
                "PCPointSet",
                "PoseChainSet",
                "PoseSet",
                "QuadbinSet",
                "S2CellSet",
            ],
        )

    def test_every_pointer_held_type_has_its_class(self):
        # Each temporal type tspatial_type admits and each set spatialset_type
        # admits is a class under TSpatial or SpatialSet, the jsonb set one under
        # Set, so a binding reaches its functions; the class and member read as
        # in #test_the_spatial_sets_carry_their_own_functions.
        om = attach_object_model(
            {
                "functions": [
                    {"name": n, "api": "public", "params": [{"name": "x", "cType": "const Temporal *"}]}
                    for n in ("th3index_in", "tquadbin_in", "ts2cell_in", "tpcpoint_in", "tpcpatch_in", "tposechain_in")
                ]
                + [
                    {"name": n, "api": "public", "params": [{"name": "s", "cType": "const Set *"}]}
                    for n in (
                        "h3indexset_in",
                        "quadbinset_in",
                        "s2cellset_in",
                        "pcpointset_in",
                        "pcpatchset_in",
                        "posechainset_in",
                        "jsonbset_in",
                    )
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        owner = {m["function"]: cls for cls, s in om["classes"].items() for m in s["methods"]}
        for fn, cls in (
            ("th3index_in", "TH3Index"),
            ("tquadbin_in", "TQuadbin"),
            ("ts2cell_in", "TS2Cell"),
            ("tpcpoint_in", "TPCPoint"),
            ("tpcpatch_in", "TPCPatch"),
            ("tposechain_in", "TPoseChain"),
            ("h3indexset_in", "H3IndexSet"),
            ("quadbinset_in", "QuadbinSet"),
            ("s2cellset_in", "S2CellSet"),
            ("pcpointset_in", "PCPointSet"),
            ("pcpatchset_in", "PCPatchSet"),
            ("posechainset_in", "PoseChainSet"),
            ("jsonbset_in", "JsonbSet"),
        ):
            self.assertEqual(owner[fn], cls)
        nodes = om["companions"]["Collection"]["nodes"]
        for leaf in ("H3IndexSet", "QuadbinSet", "S2CellSet", "PCPointSet", "PCPatchSet", "PoseChainSet"):
            self.assertEqual(nodes[leaf]["parent"], "SpatialSet")
        self.assertEqual(nodes["JsonbSet"]["parent"], "Set")
        for leaf in ("TPCPoint", "TPCPatch", "TPoseChain"):
            self.assertEqual(om["lattice"][leaf]["parent"], "TSpatial")
        # The cell indexes share TCellIndex, the class of the tcellindex_*
        # functions every cell family answers.
        for leaf in ("TH3Index", "TQuadbin", "TS2Cell"):
            self.assertEqual(om["lattice"][leaf]["parent"], "TCellIndex")
        self.assertEqual(om["lattice"]["TCellIndex"]["parent"], "TSpatial")

    def test_a_class_nothing_is_called_on_takes_what_it_makes(self):
        # Nothing is called ON a point-cloud schema — every accessor takes one
        # as an ARGUMENT — so what the class MAKES says what it is, and the
        # `char *` among those answers says nothing, being a string.
        om = attach_object_model(
            {
                "functions": [
                    {
                        "name": "meos_pc_schema",
                        "returnType": {"c": "PCSCHEMA *"},
                        "params": [{"name": "pcid", "cType": "uint32_t"}],
                    },
                    {
                        "name": "meos_pc_schema_xml",
                        "returnType": {"c": "const char *"},
                        "params": [{"name": "pcid", "cType": "uint32_t"}],
                    },
                    {
                        "name": "meos_pc_schema_compression",
                        "returnType": {"c": "const char *"},
                        "params": [{"name": "pcid", "cType": "uint32_t"}],
                    },
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["PCSchema"]["cType"], "PCSCHEMA")

    def test_a_cell_is_a_class_of_its_typedef_passed_by_value(self):
        # The by-value sibling of
        # #test_a_class_nothing_is_called_on_takes_what_it_makes: a cell
        # crosses the boundary by value, so no method takes a pointer to it,
        # and the typedef its methods take and answer is its C type, the class
        # saying it is passed by value. Each format of the cell is a method of
        # it, as every class reads and writes its own formats.
        om = attach_object_model(
            {
                "functions": [
                    {
                        "name": "h3index_in",
                        "returnType": {"c": "uint64_t", "typedef": "H3Index"},
                        "params": [{"name": "str", "cType": "const char *"}],
                    },
                    {
                        "name": "h3index_out",
                        "returnType": {"c": "char *"},
                        "params": [{"name": "cell", "cType": "uint64_t", "typedef": "H3Index"}],
                    },
                    {
                        "name": "h3index_as_hexwkb",
                        "returnType": {"c": "char *"},
                        "params": [
                            {"name": "cell", "cType": "uint64_t", "typedef": "H3Index"},
                            {"name": "variant", "cType": "uint8_t"},
                        ],
                    },
                    {
                        "name": "quadbin_get_resolution",
                        "returnType": {"c": "uint32_t"},
                        "params": [{"name": "cell", "cType": "uint64_t", "typedef": "Quadbin"}],
                    },
                    {
                        "name": "s2cell_out",
                        "returnType": {"c": "char *"},
                        "params": [{"name": "cell", "cType": "uint64_t", "typedef": "S2CellId"}],
                    },
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        for cls, ctype in (("H3Index", "H3Index"), ("Quadbin", "Quadbin"), ("S2Cell", "S2CellId")):
            self.assertEqual(om["classes"][cls]["cType"], ctype)
            self.assertTrue(om["classes"][cls]["byValue"])
        self.assertEqual(
            {m["function"] for m in om["classes"]["H3Index"]["methods"]},
            {"h3index_in", "h3index_out", "h3index_as_hexwkb"},
        )
        self.assertNotIn("byValue", om["classes"].get("PCSchema", {}))

    def test_a_type_meos_registers_in_no_enum_still_gets_a_class(self):
        # A pointer to a struct is one thing to a binding whether MEOS
        # publishes the layout or forward-declares it, so these sit in `Value`
        # beside the base values and say with a null that they name no type.
        nodes = _nodes(json.loads(MODEL.read_text())["companions"]["Value"]["nodes"])
        unregistered = {n for n, s in nodes.items() if s["kind"] == "leaf" and s["temptype"] is None}
        self.assertEqual(
            unregistered,
            {
                "PCSchema",
                "Raster",
                "BandStats",
                "RTree",
                "RTreeNNCursor",
                "SPTree",
                "SPNNCursor",
                "MeosArray",
                "SkipList",
                "SpanStats",
                "TemporalStats",
                "NDStats",
            },
        )

    def test_the_statistics_of_spans_are_a_class_and_not_methods_of_a_span(self):
        # span_stats_make takes an array of spans, so as a method of Span it
        # would have one span where MEOS reads several.
        om = attach_object_model(
            {
                "functions": [
                    self._signature(
                        "span_stats_make",
                        "SpanStats *",
                        [("spans", "const Span *"), ("count", "int"), ("nbins", "int")],
                    ),
                    self._signature("span_stats_free", "void", [("stats", "SpanStats *")]),
                    self._signature("span_width", "double", [("s", "const Span *")]),
                ],
                "structs": [{"name": "Span", "fields": []}, {"name": "SpanStats", "fields": []}],
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["SpanStats"]["cType"], "SpanStats")
        self.assertEqual({m["ooName"] for m in om["classes"]["SpanStats"]["methods"]}, {"make", "free"})
        self.assertEqual({m["function"] for m in om["classes"]["Span"]["methods"]}, {"span_width"})

    def test_the_statistics_of_temporal_and_spatial_values_are_classes(self):
        # The functions of NDStats come in two families with the same members, so
        # those of geometries and geographies carry a suffix, and a binding whose
        # language has no overloading holds each of them.
        om = attach_object_model(
            {
                "functions": [
                    self._signature("temporal_stats_make", "TemporalStats *", [("temparr", "Temporal **")]),
                    self._signature("temporal_stats_time", "SpanStats *", [("stats", "const TemporalStats *")]),
                    self._signature("tspatial_stats_make", "NDStats *", [("temparr", "Temporal **")]),
                    self._signature("tspatial_stats_free", "void", [("stats", "NDStats *")]),
                    self._signature("geo_stats_make", "NDStats *", [("geoarr", "const GSERIALIZED **")]),
                    self._signature("geo_stats_free", "void", [("stats", "NDStats *")]),
                ],
                "structs": [{"name": n, "fields": []} for n in ("TemporalStats", "SpanStats", "NDStats")],
            },
            MODEL,
            None,
        )["objectModel"]
        names = {c: {m["function"]: m["ooName"] for m in s["methods"]} for c, s in om["classes"].items()}
        self.assertEqual(
            names,
            {
                "TemporalStats": {"temporal_stats_make": "make", "temporal_stats_time": "time"},
                "NDStats": {
                    "tspatial_stats_make": "make",
                    "tspatial_stats_free": "free",
                    "geo_stats_make": "makeGeo",
                    "geo_stats_free": "freeGeo",
                },
            },
        )
        self.assertEqual(om["classes"]["TemporalStats"]["cType"], "TemporalStats")
        self.assertEqual(om["classes"]["NDStats"]["cType"], "NDStats")

    def test_the_aggregate_state_is_a_class_and_numeric_is_none(self):
        # A SkipList is what every temporal aggregate's transition function
        # takes and answers, so its class states the C type a binding wraps, as
        # #test_a_raster_is_a_class_its_functions_are_methods_of states
        # Raster's. A Numeric, a struct NumericData *, is out of binding scope
        # (scope.outOfBindingScope), so numeric_out belongs to no class.
        om = attach_object_model(
            {
                "functions": [
                    {
                        "name": "numeric_out",
                        "api": "public",
                        "returnType": {"c": "char *"},
                        "params": [
                            {"name": "num", "cType": "Numeric", "canonical": "struct NumericData *"},
                            {"name": "size_out", "cType": "size_t *"},
                        ],
                    },
                    {
                        "name": "taggstate_serialize",
                        "api": "public",
                        "returnType": {"c": "uint8_t *"},
                        "params": [{"name": "state", "cType": "SkipList *"}, {"name": "size_out", "cType": "size_t *"}],
                    },
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertNotIn("Numeric", om["classes"])
        self.assertIsNone(om["functionToClass"]["numeric_out"]["class"])
        self.assertEqual(om["classes"]["SkipList"]["cType"], "SkipList")
        self.assertEqual({m["ooName"] for m in om["classes"]["SkipList"]["methods"]}, {"serialize"})

    def test_a_class_named_as_a_struct_wraps_that_struct(self):
        # The cursor's openers take the tree they walk first and answer the
        # cursor; there are more of them than of the cursor's own methods, so
        # counting first parameters would make RTreeNNCursor an RTree.
        def opener(box):
            return {
                "name": f"rtree_nn_cursor_open_{box.lower()}",
                "api": "public",
                "returnType": {"c": "RTreeNNCursor *"},
                "params": [{"name": "rtree", "cType": "const RTree *"}, {"name": "query", "cType": f"const {box} *"}],
            }

        om = attach_object_model(
            {
                "functions": [
                    *(opener(box) for box in ("Span", "TBox", "STBox")),
                    {
                        "name": "rtree_nn_cursor_close",
                        "api": "public",
                        "returnType": {"c": "void"},
                        "params": [{"name": "cursor", "cType": "RTreeNNCursor *"}],
                    },
                ],
                "structs": [{"name": "RTree", "fields": []}, {"name": "RTreeNNCursor", "fields": []}],
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["RTreeNNCursor"]["cType"], "RTreeNNCursor")

    @staticmethod
    def _signature(name, ret, params, outs=()):
        """A public function of a synthetic catalog, as the entries of
        #test_a_class_named_as_a_struct_wraps_that_struct, with its out-parameters."""
        return {
            "name": name,
            "api": "public",
            "returnType": {"c": ret, "canonical": ret},
            "params": [{"name": n, "cType": t, "canonical": t} for n, t in params],
            "shape": {"outParams": list(outs)},
        }

    def _several_values(self, dist="double *"):
        """The functions of the records of the model, #_signature of each, the R-tree
        cursor writing its distance as ``dist``."""

        def step(prefix, cursor, dist):
            params = [("cursor", f"{cursor} *"), ("id_out", "int64 *"), ("dist_out", dist)]
            return self._signature(f"{prefix}_nn_cursor_next", "bool", params, ("id_out", "dist_out"))

        circle = [("geom", "const GSERIALIZED *"), ("radius", "double *")]
        return [
            step("rtree", "RTreeNNCursor", dist),
            step("sptree", "SPNNCursor", "double *"),
            self._signature("geom_minimum_bounding_radius", "GSERIALIZED *", circle, ("radius",)),
        ]

    def test_a_member_of_several_values_answers_a_record(self):
        om = attach_object_model({"functions": self._several_values()}, MODEL, None)["objectModel"]
        self.assertEqual(
            {n: [(f["name"], f["cType"]) for f in r["fields"]] for n, r in om["records"].items()},
            {
                "IndexNeighbor": [("id", "int64"), ("distance", "double")],
                "BoundingCircle": [("center", "GSERIALIZED *"), ("radius", "double")],
            },
        )
        got = {m["function"]: (c, m["ooName"], m["record"]) for c, s in om["classes"].items() for m in s["methods"]}
        neighbor = {
            "name": "IndexNeighbor",
            "fields": [{"name": "id", "param": "id_out"}, {"name": "distance", "param": "dist_out"}],
        }
        circle = {
            "name": "BoundingCircle",
            "fields": [{"name": "center", "result": True}, {"name": "radius", "param": "radius"}],
        }
        self.assertEqual(
            got,
            {
                "rtree_nn_cursor_next": ("RTreeNNCursor", "next", neighbor),
                "sptree_nn_cursor_next": ("SPNNCursor", "next", neighbor),
                "geom_minimum_bounding_radius": ("Geometry", "minimumBoundingRadius", circle),
            },
        )

    def _parallel_arrays(self):
        """A temporal point's coordinates, #_signature of tpoint_coords with the shape
        parser/shapeinfer.py states: the array answered, those filled beside it and their count."""
        outs = [("ycoords", "double **"), ("zcoords", "double **"), ("times", "TimestampTz **"), ("count", "int *")]
        params = [("temp", "const Temporal *"), *outs]
        fn = self._signature("tpoint_coords", "double *", params, [n for n, _ in outs])
        fn["shape"]["arrayReturn"] = {"lengthFrom": {"kind": "param", "name": "count"}}
        fn["shape"]["outputArrays"] = [{"param": n} for n, _ in outs[:3]]
        return fn

    def test_the_arrays_a_function_fills_are_fields_of_its_record(self):
        # As #test_a_member_of_several_values_answers_a_record, the fields arrays: each is typed
        # as the array it is, and the count they share is no field.
        idl = attach_object_model({"functions": [self._parallel_arrays()]}, MODEL, None)
        om = check_named_arrays(idl)["objectModel"]
        self.assertEqual(
            [(f["name"], f["cType"]) for f in om["records"]["PointCoords"]["fields"]],
            [("xcoords", "double *"), ("ycoords", "double *"), ("zcoords", "double *"), ("times", "TimestampTz *")],
        )
        (coords,) = [m for s in om["classes"].values() for m in s["methods"] if m["function"] == "tpoint_coords"]
        self.assertEqual(
            coords["record"],
            {
                "name": "PointCoords",
                "fields": [
                    {"name": "xcoords", "result": True},
                    {"name": "ycoords", "param": "ycoords"},
                    {"name": "zcoords", "param": "zcoords"},
                    {"name": "times", "param": "times"},
                ],
            },
        )

    def test_an_array_nothing_names_stops_the_run(self):
        # A column read from the array names it, and so does the flag of the absent elements.
        for sig, unnamed in (
            ({"columns": [{"name": "y", "from": "ycoords"}]}, "zcoords"),
            ({"arrayShape": {"nulls": "zcoords"}}, "ycoords"),
        ):
            idl = attach_object_model({"functions": [self._parallel_arrays()]}, MODEL, None)
            for spec in idl["objectModel"]["classes"].values():
                for m in spec["methods"]:
                    m.pop("record", None)
            idl["functions"][0]["sqlSignatures"] = [sig]
            with self.subTest(unnamed), self.assertRaisesRegex(ValueError, unnamed):
                check_named_arrays(idl)

    def test_a_record_over_the_rows_of_a_signature_stops_the_run(self):
        # The columns of a SQL signature name the rows, so a record beside them is a second answer.
        idl = attach_object_model({"functions": [self._parallel_arrays()]}, MODEL, None)
        idl["functions"][0]["sqlSignatures"] = [{"columns": [{"name": "y", "from": "ycoords"}]}]
        with self.assertRaisesRegex(ValueError, "record PointCoords: the columns"):
            check_named_arrays(idl)

    def test_a_record_the_signatures_contradict_stops_the_run(self):
        unwritten = self._several_values()
        unwritten[2]["shape"]["outParams"] = []
        for functions, structs, message in (
            (unwritten, [], "writes"),
            (self._several_values(dist="float *"), [], "another function"),
            (self._several_values(), [{"name": "BoundingCircle", "fields": []}], "the name of a class or a struct"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                attach_object_model({"functions": functions, "structs": structs}, MODEL, None)

    def test_the_array_of_an_index_search_is_made_and_read_by_its_class(self):
        # MeosArray.create is meos_array_create, so the array a search fills has
        # a name of its own; an element C declares as void * has no type.
        read = ("array", "const MeosArray *")
        ids = [("result", "const MeosArray *"), ("n", "int"), ("id", "int64 *")]
        functions = [
            self._signature("meos_array_create", "MeosArray *", [("elem_size", "int")]),
            self._signature("meos_array_count", "int", [read]),
            self._signature("meos_array_add", "void", [("array", "MeosArray *"), ("value", "void *")]),
            self._signature("meos_array_get", "void *", [read, ("n", "int")]),
            self._signature("index_result_create", "MeosArray *", []),
            self._signature("index_result_id", "bool", ids, ("id",)),
        ]
        om = attach_object_model({"functions": functions}, MODEL, None)["objectModel"]
        methods = om["classes"]["MeosArray"]["methods"]
        self.assertEqual(
            {m["function"]: m["ooName"] for m in methods if not m.get("ooExclude")},
            {
                "meos_array_create": "create",
                "meos_array_count": "count",
                "index_result_create": "createIndexResult",
                "index_result_id": "id",
            },
        )
        self.assertEqual(
            {m["function"]: m["ooExcludeReason"] for m in methods if m.get("ooExclude")},
            dict.fromkeys(("meos_array_add", "meos_array_get"), "untyped: C declares the value as void *"),
        )

    def test_no_class_wraps_a_type_the_scope_lists(self):
        # A type of hostTypes is the binding's own, and one of
        # outOfBindingScope no binding carries: a leaf whose functions take
        # one first would hand every binding a class the ruling keeps out.
        for cls, ctype, canonical in (
            ("Numeric", "Numeric", "struct NumericData *"),
            ("Interval", "const Interval *", ""),
        ):
            model = json.loads(MODEL.read_text())
            model["companions"]["Value"]["nodes"][cls] = {
                "kind": "leaf",
                "parent": "Value",
                "prefixes": [cls.lower()],
                "temptype": None,
                "doc": "",
            }
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump(model, f)
            try:
                with self.assertRaisesRegex(ValueError, f"{cls} wraps"):
                    attach_object_model(
                        {
                            "functions": [
                                {
                                    "name": cls.lower() + "_out",
                                    "api": "public",
                                    "returnType": {"c": "char *"},
                                    "params": [
                                        {"name": "v", "cType": ctype, "canonical": canonical},
                                        {"name": "size_out", "cType": "size_t *"},
                                    ],
                                },
                            ]
                        },
                        Path(f.name),
                        None,
                    )
            finally:
                os.unlink(f.name)

    def test_a_raster_is_a_class_its_functions_are_methods_of(self):
        # MEOS registers no MeosType for a raster, its tile RaQuet being the type the
        # temporal raster values carry, while every raster function takes one first.
        om = attach_object_model(
            {
                "functions": [
                    {"name": n, "api": "public", "params": [{"name": "rast", "cType": "const Raster *"}]}
                    for n in ("raster_copy", "raster_mem_size", "raster_width")
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["Raster"]["cType"], "Raster")
        names = {m["function"]: m["ooName"] for m in om["classes"]["Raster"]["methods"]}
        self.assertEqual(names, {"raster_copy": "copy", "raster_mem_size": "memSize", "raster_width": "width"})
        self.assertEqual(om["summary"]["unclassified"], 0)

    def test_a_function_named_as_its_own_prefix_still_has_a_member_name(self):
        # `meos_pc_schema` IS its class's prefix, so dropping the prefix leaves
        # nothing — the one case the override table exists for.
        om = attach_object_model(
            {
                "functions": [
                    {"name": "meos_pc_schema"},
                    {"name": "meos_pc_schema_ndims"},
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        names = {m["function"]: m["ooName"] for m in om["classes"]["PCSchema"]["methods"]}
        self.assertEqual(names, {"meos_pc_schema": "get", "meos_pc_schema_ndims": "ndims"})

    def test_class_ctype_comes_from_the_receiver(self):
        # A receiver-role method takes the value it is called on first, so its
        # pointee names what the class's instances are — which is what a
        # binding declares every wrapper in terms of.
        om = attach_object_model(
            {
                "functions": [
                    {"name": "cbuffer_srid", "params": [{"name": "cbuf", "cType": "const Cbuffer *"}]},
                    {"name": "geom_to_geog", "params": [{"name": "geo", "cType": "const GSERIALIZED *"}]},
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["CBuffer"]["cType"], "Cbuffer")
        self.assertEqual(om["classes"]["Geometry"]["cType"], "GSERIALIZED")

    def test_a_constructor_only_class_takes_its_subtypes_ctype(self):
        # `tfloatinst_make` builds a value out of a base value and a time, so
        # its first parameter says nothing about the class; the concrete class
        # is the product of a leaf and a subtype, and the subtype answers.
        om = attach_object_model(
            {
                "functions": [
                    {
                        "name": "tfloatinst_make",
                        "params": [{"name": "d", "cType": "double"}, {"name": "t", "cType": "TimestampTz"}],
                    },
                    {"name": "tinstant_value", "params": [{"name": "inst", "cType": "const TInstant *"}]},
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["TFloatInst"]["cType"], "TInstant")

    def test_a_concrete_class_is_its_subtype_whatever_its_methods_take(self):
        # `trgeometryseqset_make_gaps` is filed as an accessor and takes the
        # reference geometry first, which would read the class as a geometry;
        # the concrete class is a value of its subtype all the same, as
        # #test_a_constructor_only_class_takes_its_subtypes_ctype states it.
        om = attach_object_model(
            {
                "functions": [
                    {
                        "name": "trgeometryseqset_make_gaps",
                        "params": [
                            {"name": "geom", "cType": "const GSERIALIZED *"},
                            {"name": "instants", "cType": "TInstant **"},
                        ],
                    },
                    {"name": "tsequenceset_num_sequences", "params": [{"name": "ss", "cType": "const TSequenceSet *"}]},
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["TRGeometrySeqSet"]["cType"], "TSequenceSet")

    def test_a_class_with_no_receiver_takes_its_parents_ctype(self):
        # A collection leaf whose only method builds a set out of geographies
        # says nothing about itself either, and it is no product of a subtype;
        # its parent answers, which is the same C type by construction.
        om = attach_object_model(
            {
                "functions": [
                    {
                        "name": "geogset_make",
                        "params": [
                            {"name": "values", "cType": "const GSERIALIZED **"},
                            {"name": "count", "cType": "int"},
                        ],
                    },
                    {"name": "set_num_values", "params": [{"name": "s", "cType": "const Set *"}]},
                ]
            },
            MODEL,
            None,
        )["objectModel"]
        self.assertEqual(om["classes"]["GeogSet"]["cType"], "Set")

    def test_tree_derived(self):
        om = self._attach(["temporal_merge"])["objectModel"]
        lat = om["lattice"]
        self.assertEqual(lat["Temporal"]["depth"], 0)
        self.assertEqual(lat["TFloat"]["ancestors"], ["TNumber", "Temporal"])
        self.assertIn("TNumber", lat["Temporal"]["children"])
        self.assertEqual(lat["TFloat"]["depth"], 2)

    def test_longest_prefix_wins(self):
        # tgeompoint_ must beat tgeo_; tsequenceset_ must beat tsequence_
        idl = self._attach(["tgeompoint_trajectory", "tgeo_centroid", "tsequenceset_make", "tsequence_make"])
        ftc = idl["objectModel"]["functionToClass"]
        self.assertEqual(ftc["tgeompoint_trajectory"]["class"], "TGeomPoint")
        self.assertEqual(ftc["tgeo_centroid"]["class"], "TGeo")
        self.assertEqual(ftc["tsequenceset_make"]["class"], "TSequenceSet")
        self.assertEqual(ftc["tsequence_make"]["class"], "TSequence")

    def test_missing_file_is_noop(self):
        idl = attach_object_model({"x": 1}, ROOT / "nope.json", None)
        self.assertNotIn("objectModel", idl)

    def test_errors_source_unavailable_is_honest(self):
        om = self._attach(["temporal_merge"])["objectModel"]
        self.assertEqual(om["errors"]["status"], "source-unavailable")
        self.assertEqual(om["errors"]["raises"], {})  # not fabricated
        # The contract's codes carry through with no source; how many there are
        # is the model's to state, and a literal here is one more copy of it.
        self.assertEqual(
            [{k: v for k, v in c.items() if k != "exception"} for c in om["errors"]["codes"]],
            json.loads(MODEL.read_text())["errors"]["codes"],
        )

    def test_every_error_code_states_the_error_a_binding_raises(self):
        errors = self._attach(["temporal_merge"])["objectModel"]["errors"]
        self.assertEqual(errors["base"], ERROR_BASE)
        named = {c["name"]: c["exception"] for c in errors["codes"] if c["value"]}
        self.assertEqual(len(named), len(errors["codes"]) - 1)
        self.assertNotIn("exception", errors["codes"][0])
        self.assertEqual(len(set(named.values())), len(named))
        self.assertEqual(named["MEOS_ERR_TEXT_INPUT"], "MeosTextInputException")
        self.assertEqual(named["MEOS_ERR_MFJSON_INPUT"], "MeosMFJSONInputException")
        self.assertEqual(named["MEOS_ERR_GEOJSON_OUTPUT"], "MeosGeoJSONOutputException")
        self.assertEqual(named["MEOS_ERR_WKB_INPUT"], "MeosWKBInputException")

    def test_exception_name_spells_the_acronyms_as_the_member_names_do(self):
        self.assertEqual(exception_name("MEOS_ERR_SQL_JSON_ARRAY_NOT_FOUND"), "MeosSQLJSONArrayNotFoundException")
        self.assertEqual(exception_name("MEOS_ERR_INVALID_ARG_VALUE"), "MeosInvalidArgValueException")

    def test_scanned_errors_are_sorted_for_reproducibility(self):
        # The raises map is keyed by the public function set; iterating a set is
        # hash-seed dependent, so the keys are sorted to keep the emitted catalog
        # byte-identical across runs.
        src = (
            "Datum zzz_fn(int x) {\n"
            '  meos_error(ERROR, MEOS_ERR_INVALID_ARG_VALUE, "bad");\n}\n'
            "Datum aaa_fn(int y) {\n"
            '  meos_error(ERROR, MEOS_ERR_INVALID_ARG_TYPE, "bad");\n}\n'
            "Datum mmm_fn(int z) {\n"
            '  meos_error(ERROR, MEOS_ERR_INVALID_ARG_VALUE, "bad");\n}\n'
        )
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x.c").write_text(src)
            result = _scan_errors(Path(d), {"zzz_fn", "aaa_fn", "mmm_fn"})
        self.assertEqual(list(result), ["aaa_fn", "mmm_fn", "zzz_fn"])
        self.assertEqual(list(result), sorted(result))


class CollectionSizeTests(unittest.TestCase):
    """The ``size`` sugar of #_mark_collection_sizes: the count of a set's or a
    span set's members, paired with an n-th accessor answering a member."""

    RELATIONS = {
        "byBase": {
            "int4": {"temporal": ["tint"], "set": "intset", "span": "intspan", "spanset": "intspanset"},
            "date": {"set": "dateset", "span": "datespan", "spanset": "datespanset"},
            "timestamptz": {"set": "tstzset", "span": "tstzspan", "spanset": "tstzspanset"},
            "geometry": {"temporal": ["tgeompoint"], "set": "geomset"},
            "geography": {"temporal": ["tgeogpoint"], "set": "geogset"},
        }
    }

    @staticmethod
    def _fn(name, ctype, sqlfn, *sigs):
        """A public function on a receiver of C type `ctype`, called `sqlfn` in
        SQL by the signatures `sigs`, each ``(args, ret)``."""
        return {
            "name": name,
            "api": "public",
            "sqlfn": sqlfn,
            "params": [{"name": "v", "cType": ctype}],
            "sqlSignatures": [{"args": list(a), "ret": r} for a, r in sigs],
        }

    def _sized(self, fns, relations=RELATIONS):
        """The model over `fns` with `relations` as the catalog's typeRelations;
        answers ``{function: (class, role, ooSugar)}`` over every method."""
        idl = {"functions": fns}
        if relations is not None:
            idl["typeRelations"] = relations
        om = attach_object_model(idl, MODEL, None)["objectModel"]
        return {
            m["function"]: (cls, m["role"], m.get("ooSugar", []))
            for cls, spec in om["classes"].items()
            for m in spec["methods"]
        }

    def _members(self):
        f = self._fn
        return [
            f(
                "set_num_values",
                "const Set *",
                "numValues",
                (["intset"], "integer"),
                (["geomset"], "integer"),
                (["geogset"], "integer"),
                (["tstzset"], "integer"),
            ),
            f("intset_value_n", "const Set *", "valueN", (["intset", "integer"], "integer")),
            f(
                "geoset_value_n",
                "const Set *",
                "valueN",
                (["geomset", "integer"], "geometry"),
                (["geogset", "integer"], "geography"),
            ),
            f("tstzset_value_n", "const Set *", "valueN", (["tstzset", "integer"], "timestamptz")),
            f(
                "spanset_num_spans",
                "const SpanSet *",
                "numSpans",
                (["intspanset"], "integer"),
                (["tstzspanset"], "integer"),
            ),
            f(
                "spanset_span_n",
                "const SpanSet *",
                "spanN",
                (["intspanset", "integer"], "intspan"),
                (["tstzspanset", "integer"], "tstzspan"),
            ),
        ]

    def _non_members(self):
        f = self._fn
        return [
            # a timestamp and a date are bounds of a span set's spans, not members
            f("tstzspanset_num_timestamps", "const SpanSet *", "numTimestamps", (["tstzspanset"], "integer")),
            f(
                "tstzspanset_timestamptz_n",
                "const SpanSet *",
                "timestampN",
                (["tstzspanset", "integer"], "timestamptz"),
            ),
            f("datespanset_num_dates", "const SpanSet *", "numDates", (["datespanset"], "integer")),
            f("datespanset_date_n", "const SpanSet *", "dateN", (["datespanset", "integer"], "date")),
            # a temporal value is a function of time, not a collection
            f("temporal_num_instants", "const Temporal *", "numInstants", (["tint"], "integer")),
            f("temporal_instant_n", "const Temporal *", "instantN", (["tint", "integer"], "tint")),
            # a span is continuous and a box no collection, whatever answers an integer
            f("span_width", "const Span *", "width", (["intspan"], "integer")),
            f("stbox_srid", "const STBox *", "SRID", (["stbox"], "integer")),
        ]

    def test_the_count_of_a_set_and_of_a_span_set_is_their_size(self):
        got = self._sized(self._members() + self._non_members())
        self.assertEqual(got["set_num_values"], ("Set", "accessor", ["size"]))
        self.assertEqual(got["spanset_num_spans"], ("SpanSet", "accessor", ["size"]))
        self.assertEqual(
            sorted(f for f, (_c, _r, s) in got.items() if "size" in s), ["set_num_values", "spanset_num_spans"]
        )

    def test_a_count_of_bounds_instants_or_no_collection_is_no_size(self):
        got = self._sized(self._members() + self._non_members())
        # each refuting count is an accessor, so the rule is what turns it away
        for fn, cls in (
            ("tstzspanset_num_timestamps", "TsTzSpanSet"),
            ("datespanset_num_dates", "DateSpanSet"),
            ("temporal_num_instants", "Temporal"),
            ("span_width", "Span"),
            ("stbox_srid", "STBox"),
        ):
            self.assertEqual(got[fn], (cls, "accessor", []), fn)

    def test_a_count_whose_pair_is_missing_for_one_type_is_no_size(self):
        # set_num_values is called on geomset, which no valueN reaches here
        fns = [fn for fn in self._members() if fn["name"] != "geoset_value_n"]
        self.assertEqual(self._sized(fns)["set_num_values"], ("Set", "accessor", []))

    def test_without_the_type_relations_nothing_is_a_size(self):
        # No typeRelations in the catalog and no source to read them from, as
        # #test_attaching_without_the_source_says_so_rather_than_emptying attaches
        saved = {k: os.environ.pop(k, None) for k in ("MOBILITYDB_SRC", "MDB_SRC_ROOT")}
        try:
            got = self._sized(self._members(), relations=None)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        self.assertEqual(got["set_num_values"], ("Set", "accessor", []))
        self.assertFalse(any("size" in s for _c, _r, s in got.values()))

    def test_every_set_and_span_set_of_the_catalog_has_one_size(self):
        idl_path = ROOT / "output" / "meos-idl.json"
        if not idl_path.exists():
            self.skipTest(f"{idl_path} not generated; run `python run.py` first")
        idl = json.loads(idl_path.read_text())
        om = idl["objectModel"]
        nodes = {
            n: s for fam in om["companions"].values() if isinstance(fam, dict) for n, s in fam.get("nodes", {}).items()
        }
        by_type = {s["temptype"][2:].lower(): n for n, s in nodes.items() if s.get("temptype")}
        sized = {
            cls: m["function"]
            for cls, spec in om["classes"].items()
            for m in spec["methods"]
            if "size" in m.get("ooSugar", [])
        }
        expected = {}
        for rel in idl["typeRelations"]["byBase"].values():
            expected[rel.get("set")] = "set_num_values"
            expected[rel.get("spanset")] = "spanset_num_spans"
        expected.pop(None, None)
        for sqltype, fn in expected.items():
            cls = by_type[sqltype]
            chain = [cls, *nodes[cls]["ancestors"]]
            self.assertEqual([sized[c] for c in chain if c in sized], [fn], sqltype)
        # nothing else: no span, box, temporal or value class has a size
        self.assertEqual(sized, {"Set": "set_num_values", "SpanSet": "spanset_num_spans"})


# ---------------------------------------------------------------------------
# Drift gate: the curated lattice must equal what MEOS actually defines.
# ---------------------------------------------------------------------------


def _brace_body(text: str, start: int) -> str:
    depth, i = 0, text.index("{", start)
    j = i
    while j < len(text):
        depth += (text[j] == "{") - (text[j] == "}")
        if depth == 0:
            return text[i : j + 1]
        j += 1
    return text[i:]


def _predicate_temptypes(cat_src: str, name: str) -> set:
    m = re.search(r"\n" + name + r"\(MeosType \w+(?:\s+[A-Z_]+)?\)\s*", cat_src)
    body = _brace_body(cat_src, m.end())
    return {t for t in re.findall(r"\bT_T[A-Z0-9_]+\b", body)}


def _enum_block(text: str, end_marker: str) -> dict:
    end = text.index(end_marker)
    start = text.rindex("typedef enum", 0, end)
    block = text[start:end]
    return {n: int(v) for n, v in re.findall(r"\b([A-Z][A-Z0-9_]+)\s*=\s*(\d+)", block)}


class SourceRootResolutionTest(unittest.TestCase):
    """The resolver answers over the checkout the provisioning names.

    The directory name belongs to the provisioner: the CI action checks MobilityDB
    out as ``_mobilitydb_src`` and hands the parse ``MDB_SRC_ROOT``, while the
    literal probe names ``_mobilitydb``.  A resolver reading only the literal name
    reports no source over a tree that is present, and the catalog then carries
    neither the object model nor the type relations the source states.
    """

    def _tree(self, d):
        src = Path(d) / "meos" / "src" / "temporal"
        src.mkdir(parents=True)
        (src / "meos_catalog.c").write_text("/* catalog */\n")
        return Path(d)

    def test_provisioned_root_resolves_whatever_the_directory_is_called(self):
        with tempfile.TemporaryDirectory() as d:
            root = self._tree(Path(d) / "_mobilitydb_src")
            saved = {k: os.environ.pop(k, None) for k in ("MOBILITYDB_SRC", "MDB_SRC_ROOT")}
            try:
                os.environ["MDB_SRC_ROOT"] = str(root)
                self.assertEqual(find_mobilitydb_src(), root / "meos" / "src")
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_no_source_still_answers_none(self):
        # From a directory holding no checkout, so the relative `_mobilitydb`
        # probe cannot answer and the result is the resolver's own.
        saved = {k: os.environ.pop(k, None) for k in ("MOBILITYDB_SRC", "MDB_SRC_ROOT")}
        cwd = os.getcwd()
        try:
            os.environ["MDB_SRC_ROOT"] = "/no/such/checkout"
            with tempfile.TemporaryDirectory() as empty:
                os.chdir(empty)
                self.assertIsNone(find_mobilitydb_src())
        finally:
            os.chdir(cwd)
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


_SRC = find_mobilitydb_src(ROOT / "meos" / "include")
_CAT_C = (_SRC / "temporal" / "meos_catalog.c") if _SRC else None

#: The public headers, in whichever of the two trees carries them. An enum is
#: looked up across all of them rather than in one named file: `errorCode` is
#: declared in `meos_error.h` and `tempSubtype` in `meos.h`, and either can move
#: to another public header without ceasing to be the source of truth.
_HEADER_DIRS = [d for d in ((_SRC.parent / "include") if _SRC else None, ROOT / "meos" / "include") if d and d.is_dir()]
_HEADERS = [h for d in _HEADER_DIRS for h in sorted(d.glob("meos*.h"))]


def _enum_from_headers(end_marker: str) -> dict:
    """The enum ending at ``end_marker``, from the public header declaring it."""
    for h in _HEADERS:
        text = h.read_text(errors="ignore")
        if end_marker in text:
            return _enum_block(text, end_marker)
    raise AssertionError(
        f"no public header declares `{end_marker}` (searched {len(_HEADERS)} under {[str(d) for d in _HEADER_DIRS]})"
    )


_SYNTHETIC_CATALOG = """
static const reltype_catalog_struct MEOS_RELTYPE_CATALOG[] =
{
  [T_TBOOL] = { .type_bboxtype = T_TSTZSPAN, .temptype_basetype = T_BOOL },
  [T_TNEW]  = { .type_bboxtype = T_TSTZSPAN, .temptype_basetype = T_NEW },
};

bool
demo_type(MeosType type)
{
  return (type == T_TBOOL ||
    /* the doubleX are internal aggregation types */
    type == T_TDOUBLE2 ||
    type == T_TNEW);
}
"""


class MembershipDerivationTest(unittest.TestCase):
    """The membership comes from the source, so a type MEOS adds arrives free."""

    def test_a_type_added_to_a_predicate_is_read_with_no_model_edit(self):
        # The property the derivation exists for.
        self.assertEqual(predicate_temptypes(_SYNTHETIC_CATALOG, "demo_type"), ["T_TBOOL", "T_TNEW"])

    def test_the_internal_aggregation_types_stay_out_of_the_model(self):
        self.assertNotIn("T_TDOUBLE2", predicate_temptypes(_SYNTHETIC_CATALOG, "demo_type"))

    def test_a_predicate_the_source_does_not_declare_raises(self):
        with self.assertRaises(MembershipUnavailable):
            predicate_temptypes(_SYNTHETIC_CATALOG, "no_such_type")

    def test_derive_fills_predicate_nodes_and_leaf_base_types(self):
        nodes = {
            "Demo": {"kind": "root", "predicate": "demo_type"},
            "TBool": {"kind": "leaf", "predicate": None, "temptypes": ["T_TBOOL"]},
        }
        derive_membership(nodes, _SYNTHETIC_CATALOG, temptype_basetypes(_SYNTHETIC_CATALOG))
        self.assertEqual(nodes["Demo"]["temptypes"], ["T_TBOOL", "T_TNEW"])
        self.assertEqual(nodes["TBool"]["cBaseType"], "T_BOOL")

    def test_a_leaf_whose_type_the_catalog_does_not_relate_raises(self):
        nodes = {"TGhost": {"kind": "leaf", "predicate": None, "temptypes": ["T_TGHOST"]}}
        with self.assertRaises(MembershipUnavailable):
            derive_membership(nodes, _SYNTHETIC_CATALOG, temptype_basetypes(_SYNTHETIC_CATALOG))

    def test_a_leaf_of_a_type_the_release_line_lacks_is_not_a_class_of_it(self):
        # #test_a_leaf_whose_type_the_catalog_does_not_relate_raises on a release line
        # whose MEOS_TYPE_NAMES does not list the type at all (stable-1.3 has no tjsonb):
        # the leaf is dropped, while one the line lists but does not relate still raises.
        names = 'static const char *MEOS_TYPE_NAMES[] =\n{\n  [T_TBOOL] = "tbool",\n  [T_TGHOST] = "tghost",\n};\n'
        nodes = {
            "Demo": {"kind": "root", "predicate": "demo_type"},
            "TBool": {"kind": "leaf", "predicate": None, "temptypes": ["T_TBOOL"]},
            "TJsonb": {"kind": "leaf", "predicate": None, "temptypes": ["T_TJSONB"]},
        }
        kept = release_nodes(nodes, names + _SYNTHETIC_CATALOG)
        self.assertEqual(sorted(kept), ["Demo", "TBool"])
        ghost = {"TGhost": {"kind": "leaf", "predicate": None, "temptypes": ["T_TGHOST"]}}
        kept = release_nodes(ghost, names + _SYNTHETIC_CATALOG)
        with self.assertRaises(MembershipUnavailable):
            derive_membership(kept, _SYNTHETIC_CATALOG, temptype_basetypes(_SYNTHETIC_CATALOG))

    def test_a_catalog_whose_type_names_do_not_parse_keeps_every_node(self):
        # No MEOS_TYPE_NAMES read is a lost parse, not a release line without types:
        # every node stays, and the derivation reports the leaf it cannot relate.
        nodes = {"TJsonb": {"kind": "leaf", "predicate": None, "temptypes": ["T_TJSONB"]}}
        self.assertEqual(release_nodes(nodes, _SYNTHETIC_CATALOG), nodes)

    def test_attaching_without_the_source_says_so_rather_than_emptying(self):
        # A class naming no type would read the same as one MEOS has no type
        # for, so the status says which it is — as the error contract does.
        saved = os.environ.pop("MDB_SRC_ROOT", None)
        try:
            om = attach_object_model({"functions": []}, MODEL, None)["objectModel"]
            self.assertEqual(om["membership"]["status"], "source-unavailable")
            self.assertNotIn("temptypes", om["lattice"]["Temporal"])
        finally:
            if saved is not None:
                os.environ["MDB_SRC_ROOT"] = saved

    @unittest.skipUnless(_CAT_C and _CAT_C.exists(), "MobilityDB sources not available (run setup.py)")
    def test_attaching_with_the_source_says_it_derived(self):
        om = attach_object_model({"functions": []}, MODEL, _SRC)["objectModel"]
        self.assertEqual(om["membership"], {"status": "derived", "source": "meos/src/temporal/meos_catalog.c"})
        self.assertIn("T_TPOSECHAIN", om["lattice"]["Temporal"]["temptypes"])


class ClassNameTest(unittest.TestCase):
    """The class of a type is named as the catalog's MEOS_TYPE_NAMES names it."""

    _CAMEL = (
        "static const struct\n{\n  const char *name;\n  const char *camel;\n"
        "} MEOS_TYPE_NAMES[] =\n{\n"
        '  [T_TBIGINT] = { "tbigint", "TBigInt" },\n'
        '  [T_NPOINT] = { "npoint", "NPoint" },\n'
        '  [T_INT4RANGE] = { "int4range", NULL },\n};\n'
    )

    @staticmethod
    def _model(leaf, value):
        return {
            "lattice": {
                leaf: {"kind": "leaf", "temptypes": ["T_TBIGINT"]},
                "TNumber": {"kind": "abstract", "temptypes": ["T_TBIGINT"]},
            },
            "companions": {"Value": {"nodes": {value: {"kind": "leaf", "temptype": "T_NPOINT"}}}},
        }

    def test_a_class_named_otherwise_raises(self):
        # #release_nodes reads the names of the same table: a leaf whose name is not
        # the CamelCase name of its type is a disagreement, for a lattice leaf and a
        # companion leaf alike
        with self.assertRaises(ValueError) as e:
            check_class_names(self._model("TBigint", "Npoint"), self._CAMEL)
        self.assertIn("TBigint models T_TBIGINT, which MEOS_TYPE_NAMES names TBigInt", str(e.exception))
        self.assertIn("Npoint models T_NPOINT", str(e.exception))

    def test_the_names_of_the_catalog_pass(self):
        # An abstract class admitting the type is not its class, and a type no binding
        # names (NULL) names no class
        check_class_names(self._model("TBigInt", "NPoint"), self._CAMEL)
        self.assertEqual(type_camel_names(self._CAMEL), {"T_TBIGINT": "TBigInt", "T_NPOINT": "NPoint"})

    def test_a_catalog_of_names_alone_compares_nothing(self):
        # A release line whose rows hold the name alone (stable-1.3) names no class
        names = 'static const char *MEOS_TYPE_NAMES[] =\n{\n  [T_TBIGINT] = "tbigint",\n};\n'
        self.assertEqual(type_camel_names(names), {})
        check_class_names(self._model("TBigint", "Npoint"), names)


@unittest.skipUnless(_CAT_C and _CAT_C.exists(), "MobilityDB sources not available (run setup.py)")
class DriftGate(unittest.TestCase):
    """What the ATTACHED model says, against what MEOS says.

    The model file no longer states the membership, so there is no copy left to
    drift; what these hold is that the derivation reaches the published lattice
    and answers what the source answers.
    """

    @classmethod
    def setUpClass(cls):
        cls.d = json.loads(MODEL.read_text())
        cls.cat = _CAT_C.read_text(errors="ignore")
        # A predicate may live beside the catalog (`tcellindex_type` in
        # tcellindex.c), so membership reads the sources the model reads.
        cls.pred_src = membership_source(_CAT_C)
        cls.attached = attach_object_model({"functions": []}, MODEL, _SRC)["objectModel"]
        cls.lat = _nodes(cls.attached["lattice"])

    def test_the_model_file_names_its_classes_as_the_catalog(self):
        # #test_a_class_named_otherwise_raises over the model file and the catalog of the
        # source root, when that catalog holds the CamelCase names
        check_class_names(self.d, self.cat)

    def test_the_model_file_states_no_membership_of_its_own(self):
        # The property the derivation exists for: a copy is what drifts, so
        # there must be none to drift. A leaf still names the ONE type it
        # models — that is the class's identity, not a copy of MEOS.
        for node, spec in _nodes(self.d["lattice"]).items():
            if spec.get("predicate"):
                self.assertNotIn("temptypes", spec, f"{node} copies membership")
            self.assertNotIn("cBaseType", spec, f"{node} copies its base type")
        for name, t in _nodes(self.d["traits"]).items():
            self.assertNotIn("temptypes", t, f"{name} copies membership")

    def test_predicate_membership_matches_source(self):
        checked = 0
        for node, spec in self.lat.items():
            pred = spec.get("predicate")
            if not pred:
                continue
            derived = set(_predicate_temptypes(self.pred_src, pred)) - _INTERNAL
            self.assertEqual(set(spec["temptypes"]), derived, f"{node} ({pred}) does not answer its predicate")
            checked += 1
        self.assertTrue(checked, "no node carries a predicate — derivation ran?")

    def test_traits_match_source(self):
        traits = _nodes(self.attached["traits"])
        self.assertTrue(traits, "no trait attached")
        for name, t in traits.items():
            derived = set(_predicate_temptypes(self.pred_src, t["predicate"]))
            self.assertEqual(set(t["temptypes"]), derived - _INTERNAL, name)

    def test_every_temporal_type_has_a_leaf_class(self):
        # The root's membership comes from `temporal_type()`, so the root
        # already knows every temporal type MEOS admits. A LEAF is what gives
        # one of them a class, and a type the root admits while no leaf claims
        # it is a type the object model cannot express: a binding projected
        # from this lattice reaches it only through the flat C surface.
        #
        # This is coverage, not membership — the assertions above hold each
        # node to its own predicate and pass whether or not a type has a class
        # at all, which is why the gap survived them.
        root = self.lat["Temporal"]
        admitted = set(root["temptypes"]) - _INTERNAL
        self.assertTrue(admitted, "the root claims no temporal type")

        claimed = {t for spec in self.lat.values() if spec["kind"] == "leaf" for t in spec["temptypes"]}
        self.assertTrue(claimed, "no leaf claims a temporal type")

        # A type may not be claimed twice: two classes for one type is an
        # ambiguity the projection cannot resolve.
        seen = {}
        for node, spec in self.lat.items():
            if spec["kind"] != "leaf":
                continue
            for t in spec["temptypes"]:
                self.assertNotIn(t, seen, f"{t} is claimed by both {seen.get(t)} and {node}")
                seen[t] = node

        self.assertEqual(
            admitted - claimed,
            _UNMODELLED,
            "the set of temporal types with no leaf class moved; "
            "give the new one a class, or record it in _UNMODELLED "
            "with the reason it has none",
        )
        self.assertEqual(claimed - admitted, set(), "leaf classes modelling a type MEOS does not admit")

    def test_every_bbox_type_has_a_companion_class(self):
        # A temporal value stores a box, and `MEOS_RELTYPE_CATALOG` names which
        # one per type in its `type_bboxtype` column. Every box named there is
        # a class a method returns, so the column is the coverage oracle: a box
        # type MEOS gains fails here until a companion class carries it.
        boxes = set(bbox_types(self.cat))
        self.assertTrue(boxes, "the relation catalog names no bounding box")
        claimed = {
            spec["temptype"]
            for fam in _nodes(self.attached["companions"])
            for spec in _nodes(self.attached["companions"][fam]["nodes"]).values()
            if spec["kind"] == "leaf" and spec.get("temptype")
        }
        self.assertEqual(
            boxes - claimed,
            set(),
            "a box type the relation catalog names has no companion class, so the method answering it is untypable",
        )

    def test_every_byreference_base_type_has_a_value_class(self):
        # The Value hierarchy exists so a method taking or answering a base
        # value can be typed, and a base value crosses the boundary as a
        # pointer unless `basetype_byvalue` names its type. So the types that
        # predicate does NOT name are exactly the ones needing a class, and
        # MEOS gaining one reaches here with no edit in the model file.
        #
        # Coverage, not membership: the extras below are types no membership
        # predicate admits, so nothing derives them and the file states them.
        needed = set(byreference_basetypes(self.cat))
        self.assertTrue(needed, "no base type crosses by reference")

        nodes = _nodes(self.attached["companions"]["Value"]["nodes"])
        seen = {}
        for node, spec in nodes.items():
            if spec["kind"] != "leaf":
                continue
            tt = spec["temptype"]
            if tt is None:
                # A type MEOS registers in no enum: a class for it is still
                # needed to type the methods naming it, and the coverage this
                # gate measures is over the types MEOS DOES register.
                continue
            self.assertNotIn(tt, seen, f"{tt} is claimed by both {seen.get(tt)} and {node}")
            seen[tt] = node

        self.assertEqual(
            needed - set(seen),
            set(),
            "a base type MEOS passes by reference has no Value class, so every method naming it stays untypable",
        )
        self.assertEqual(
            set(seen) - needed,
            {"T_NSEGMENT", "T_RAQUET", "T_JSONPATH", "T_H3INDEX", "T_QUADBIN", "T_S2CELL"},
            "the Value classes MEOS admits without making them "
            "base types passed by reference moved; each is a "
            "MeosType a signature names, the cells passed by "
            "value, and this states which",
        )
        self.assertEqual(
            {n for n, s in nodes.items() if s.get("byValue")},
            {"H3Index", "Quadbin", "S2Cell"},
            "a Value class passed by value is a grid cell",
        )

    def test_leaf_base_types_match_catalog(self):
        # The relation is a `.temptype_basetype` field of the type-indexed
        # MEOS_RELTYPE_CATALOG; read it through the parser that already reads
        # that array rather than matching its shape a second time here.
        pairs = temptype_basetypes(self.cat)
        self.assertTrue(pairs, "MEOS_RELTYPE_CATALOG yielded no base type")
        leaves = 0
        for node, spec in self.lat.items():
            if spec["kind"] == "leaf":
                tt = spec["temptypes"][0]
                self.assertEqual(spec["cBaseType"], pairs[tt], f"{node} base type does not answer the catalog")
                leaves += 1
        self.assertTrue(leaves, "no leaf attached")

    @unittest.skipUnless(_HEADERS, "MEOS public headers not available")
    def test_every_function_of_a_record_is_declared(self):
        # The functions of the model's records against the headers, as
        # #test_enums_match_source reads the enums there: a function MEOS names
        # otherwise would leave its member with no record.
        text = "\n".join(h.read_text(errors="ignore") for h in _HEADERS)
        for name, spec in _nodes(self.d["records"]).items():
            for fname in spec["functions"]:
                self.assertRegex(text, rf"\b{fname}\s*\(", f"{name} names {fname}, which no header declares")

    @unittest.skipUnless(_HEADERS, "MEOS public headers not available")
    def test_enums_match_source(self):
        sub = _enum_from_headers("} tempSubtype;")
        for v in self.d["axes"]["subtype"]["values"]:
            self.assertEqual(sub[v["name"]], v["value"], v["name"])
        err = _enum_from_headers("} errorCode;")
        for c in self.d["errors"]["codes"]:
            self.assertEqual(err[c["name"]], c["value"], c["name"])
        self.assertEqual(len(self.d["errors"]["codes"]), len(err))


if __name__ == "__main__":
    unittest.main(verbosity=2)
