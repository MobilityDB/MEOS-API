"""Unit tests for parser/nullresult.py.

Runs without libclang or pytest:  python3 tests/test_nullresult.py

Covers the three behaviours the field depends on: (1) the guard is read from the
PG wrapper that states it, (2) a wrapper that delegates `fcinfo` to a shared
helper inherits the helper's guard -- a third of the tree takes that shape, and
reading only the wrapper reports the whole restriction family as always
answering -- and (3) a `PG_ARGISNULL` guard is NOT an absence guard, since it
propagates a null argument rather than saying whether an answer exists, and
nor is a shortcut reading the raw arguments ahead of the guard on the result.
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from parser.nullresult import (attach_null_result, extract_null_results, no_answer,
                               no_answer_test)


def _tree(text, rel="src/temporal/temporal.c"):
    """A mobilitydb-shaped checkout holding one wrapper source."""
    root = tempfile.mkdtemp()
    p = Path(root) / "mobilitydb" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return str(Path(root) / "mobilitydb" / "src")


class GuardTests(unittest.TestCase):
    def test_reads_the_guard_the_wrapper_states(self):
        src = _tree("""
Datum
Temporal_at_value(PG_FUNCTION_ARGS)
{
  Temporal *result = temporal_at_value(temp, value);
  if (! result)
    PG_RETURN_NULL();
  PG_RETURN_TEMPORAL_P(result);
}
""")
        self.assertEqual({"Temporal_at_value": "if (! result)"},
                         extract_null_results(src))

    def test_a_sentinel_guard_is_carried_verbatim(self):
        src = _tree("""
Datum
NAD_tpoint_geo(PG_FUNCTION_ARGS)
{
  double result = nad_tpoint_geo(temp, gs);
  if (result == DBL_MAX)
    PG_RETURN_NULL();
  PG_RETURN_FLOAT8(result);
}
""")
        self.assertEqual({"NAD_tpoint_geo": "if (result == DBL_MAX)"},
                         extract_null_results(src))

    def test_a_wrapper_that_always_answers_carries_no_guard(self):
        src = _tree("""
Datum
Tbool_out(PG_FUNCTION_ARGS)
{
  char *result = tbool_out(temp);
  PG_RETURN_CSTRING(result);
}
""")
        self.assertEqual({}, extract_null_results(src))


class DelegationTests(unittest.TestCase):
    def test_a_delegating_wrapper_inherits_its_helper_guard(self):
        src = _tree("""
static Datum
Temporal_restrict_timestamptz(FunctionCallInfo fcinfo, bool atfunc)
{
  Temporal *result = temporal_restrict_timestamptz(temp, t, atfunc);
  if (! result)
    PG_RETURN_NULL();
  PG_RETURN_TEMPORAL_P(result);
}

Datum
Temporal_at_timestamptz(PG_FUNCTION_ARGS)
{
  return Temporal_restrict_timestamptz(fcinfo, REST_AT);
}
""")
        found = extract_null_results(src)
        self.assertEqual("if (! result)", found.get("Temporal_at_timestamptz"))

    def test_a_delegation_cycle_terminates(self):
        # A ring names no guard and must not hang or recurse without end.
        src = _tree("""
Datum
A_wrapper(PG_FUNCTION_ARGS)
{
  return B_wrapper(fcinfo);
}

Datum
B_wrapper(PG_FUNCTION_ARGS)
{
  return A_wrapper(fcinfo);
}
""")
        self.assertEqual({}, extract_null_results(src))


class ArgIsNullTests(unittest.TestCase):
    def test_an_argument_null_guard_is_not_an_absence_guard(self):
        # PG_ARGISNULL says the CALLER passed nothing, which is already carried
        # by shape.nullable and says nothing about whether an answer exists.
        src = _tree("""
Datum
Temporal_tcount_transfn(PG_FUNCTION_ARGS)
{
  if (PG_ARGISNULL(0))
    PG_RETURN_NULL();
  PG_RETURN_POINTER(result);
}
""")
        self.assertEqual({}, extract_null_results(src))

    def test_an_argument_shortcut_does_not_hide_the_result_guard(self):
        # The sibling of #test_an_argument_null_guard_is_not_an_absence_guard: a
        # wrapper may answer NULL before the MEOS call from the raw argument
        # datums (the shape of the generated wrapper NAD_tnumber_tnumber); the
        # guard on the result is the one that states absence.
        src = _tree("""
Datum
NAD_tnumber_tnumber(PG_FUNCTION_ARGS)
{
  if (temporal_slices_share_no_time(PG_GETARG_DATUM(0),
      PG_GETARG_DATUM(1)))
    PG_RETURN_NULL();
  Temporal *temp1 = PG_GETARG_TEMPORAL_P(0);
  Temporal *temp2 = PG_GETARG_TEMPORAL_P(1);
  MeosType basetype = temptype_basetype(temp1->temptype);
  Datum result = nad_tnumber_tnumber(temp1, temp2);
  if (datum_eq(result, distance_sentinel(basetype), basetype))
    PG_RETURN_NULL();
  PG_RETURN_FLOAT8(distance_double(result, basetype));
}
""")
        self.assertEqual({"NAD_tnumber_tnumber":
                          "if (datum_eq(result, distance_sentinel(basetype), basetype))"},
                         extract_null_results(src))


    def test_an_argument_check_does_not_hide_the_result_guard(self):
        # A wrapper checking the validity of its arguments answers NULL there
        # (the shape of NAD_tnumber_tbox); MEOS raises on that case, and the
        # guard on the result is the one that states absence.
        src = _tree("""
Datum
NAD_tnumber_tbox(PG_FUNCTION_ARGS)
{
  Temporal *temp = PG_GETARG_TEMPORAL_P(0);
  TBox *box = PG_GETARG_TBOX_P(1);
  if (! ensure_valid_tnumber_tbox(temp, box) ||
      ! ensure_has_X(T_TBOX, box->flags))
  {
    PG_FREE_IF_COPY(temp, 0);
    PG_RETURN_NULL();
  }
  Datum result = nad_tnumber_tbox(temp, box);
  bool none = datum_eq(result, distance_sentinel(basetype), basetype);
  PG_FREE_IF_COPY(temp, 0);
  if (none)
    PG_RETURN_NULL();
  PG_RETURN_FLOAT8(distance_double(result, basetype));
}
""")
        self.assertEqual({"NAD_tnumber_tbox": "if (none)"}, extract_null_results(src))

    def test_a_wrapper_checking_only_its_arguments_carries_no_guard(self):
        src = _tree("""
Datum
NAD_intspan_tbox(PG_FUNCTION_ARGS)
{
  Span *s = PG_GETARG_SPAN_P(0);
  TBox *box = PG_GETARG_TBOX_P(1);
  if (! ensure_has_X(T_TBOX, box->flags))
    PG_RETURN_NULL();
  PG_RETURN_FLOAT8(nad_span_tbox(s, box));
}
""")
        self.assertEqual({}, extract_null_results(src))


class AttachTests(unittest.TestCase):
    def test_the_field_rides_the_existing_wrapper_link(self):
        src = _tree("""
Datum
Temporal_at_value(PG_FUNCTION_ARGS)
{
  if (! result)
    PG_RETURN_NULL();
  PG_RETURN_TEMPORAL_P(result);
}
""")
        idl = {"functions": [
            {"name": "temporal_at_value", "mdbC": "Temporal_at_value",
             "returnType": {"c": "Temporal *", "canonical": "Temporal *"}},
            {"name": "temporal_out", "mdbC": "Temporal_out"},
            {"name": "unwrapped"},
        ]}
        idl, n, unstated = attach_null_result(idl, src)
        self.assertEqual(1, n)
        self.assertEqual([], unstated)
        self.assertEqual("if (! result)",
                         idl["functions"][0]["shape"]["nullableResult"])
        # A wrapper with no guard, and a function with no wrapper at all, are
        # left without the field rather than given a false one.
        self.assertNotIn("shape", idl["functions"][1])
        self.assertNotIn("shape", idl["functions"][2])


def _fn(canonical, outs=()):
    """A catalog function of the given C return, as #_tree is a wrapper source."""
    shape = {"outParams": list(outs)} if outs else {}
    return {"name": "f", "returnType": {"c": canonical, "canonical": canonical},
            "shape": shape}


class NoAnswerTests(unittest.TestCase):
    """The encoding of an absent answer read from the C return and the guard,
    in the shape of #GuardTests, which reads the guard itself."""

    def test_a_pointer_answers_null(self):
        self.assertEqual("null", no_answer(_fn("Temporal *"), "if (! result)"))

    def test_a_bool_beside_an_out_parameter_answers_false(self):
        self.assertEqual("false", no_answer(_fn("bool", ["value"]), "if (! found)"))

    def test_a_signed_number_read_by_its_sign_answers_negative(self):
        self.assertEqual("negative", no_answer(_fn("int"), "if (result < 0)"))
        self.assertEqual("negative", no_answer(_fn("double"), "if (result < 0.0)"))
        self.assertEqual("negative", no_answer(_fn("int64_t"), "if (none)"))

    def test_an_aggregate_state_states_no_absence(self):
        self.assertIsNone(no_answer(_fn("SkipList *"), "if (! state)"))

    def test_an_empty_array_and_a_tested_value_name_no_encoding(self):
        """An empty SQL array is checked as #test_an_argument_check_states_no_absence
        checks an argument; a tested value is no encoding of #no_answer."""
        self.assertIsNone(no_answer(_fn("Temporal **", ["count"]),
                                    "if (count == 0) { PG_FREE_IF_COPY(array, 0);"))
        self.assertIsNone(no_answer(_fn("double"), "if (result == DBL_MAX)"))
        # 0 is outside the domain of a cell, not of an integer: an SRID 0 is one
        self.assertIsNone(no_answer(_fn("int32_t"), "if (result == 0)"))

    def test_a_cell_read_as_zero_answers_zero(self):
        """A cell identifier, as #test_a_pointer_answers_null a pointer."""
        def cell(typedef):
            f = _fn("uint64_t")
            f["returnType"]["typedef"] = typedef
            return f
        self.assertEqual("zero", no_answer(cell("H3Index"), "if (cell == (H3Index) 0)"))
        self.assertEqual("zero", no_answer(cell("Quadbin"), "if (! result)"))
        self.assertEqual("zero", no_answer(cell("S2CellId"), "if (result == 0)"))
        self.assertIsNone(no_answer(cell("Quadbin"), "if (result < 0)"))

    def test_an_srid_read_as_invalid_answers_invalid(self):
        """An SRID, as #test_a_cell_read_as_zero_answers_zero a cell."""
        self.assertEqual("invalid", no_answer(_fn("int32_t"),
                                              "if (result == SRID_INVALID)"))
        self.assertIsNone(no_answer(_fn("bool"), "if (result == SRID_INVALID)"))

    def test_an_absence_no_encoding_names_is_listed(self):
        src = _tree("""
Datum
Npoint_position(PG_FUNCTION_ARGS)
{
  double result = npoint_position(np);
  if (result == DBL_MAX)
    PG_RETURN_NULL();
  PG_RETURN_FLOAT8(result);
}
""")
        idl = {"functions": [dict(_fn("double"), name="npoint_position",
                                  mdbC="Npoint_position")]}
        idl, n, unstated = attach_null_result(idl, src)
        self.assertEqual((1, ["npoint_position"]), (n, unstated))
        self.assertNotIn("noAnswer", idl["functions"][0]["shape"])


class NoAnswerTestTests(unittest.TestCase):
    """The comparison a binding reads an absent scalar answer by, its value
    evaluated, as #NoAnswerTests reads the encoding."""

    MACROS = {"SRID_INVALID": 1000001, "SRID_UNKNOWN": 0}

    def test_each_scalar_encoding_states_a_comparison_and_a_value(self):
        self.assertEqual({"op": "<", "value": 0}, no_answer_test("negative", self.MACROS))
        self.assertEqual({"op": "==", "value": 0}, no_answer_test("zero", self.MACROS))
        self.assertEqual({"op": "==", "value": 1000001},
                         no_answer_test("invalid", self.MACROS))

    def test_a_pointer_and_a_bool_state_no_comparison(self):
        self.assertIsNone(no_answer_test("null", self.MACROS))
        self.assertIsNone(no_answer_test("false", self.MACROS))

    def test_an_absent_macro_states_no_test(self):
        """The source-tree headers, which state no SRID_INVALID."""
        self.assertIsNone(no_answer_test("invalid", {}))
        self.assertEqual({"op": "<", "value": 0}, no_answer_test("negative", {}))

    def test_the_test_rides_beside_the_encoding(self):
        src = _tree("""
Datum
Pointcloud_schema_srid(PG_FUNCTION_ARGS)
{
  int32_t result = meos_pc_schema_srid(pcid);
  if (result == SRID_INVALID)
    PG_RETURN_NULL();
  PG_RETURN_INT32(result);
}

Datum
Nad_tgeo_tgeo(PG_FUNCTION_ARGS)
{
  double result = nad_tgeo_tgeo(temp1, temp2);
  if (result < 0.0)
    PG_RETURN_NULL();
  PG_RETURN_FLOAT8(result);
}
""")
        idl = {"macros": [{"name": "SRID_INVALID", "value": 1000001}],
               "functions": [
                   dict(_fn("int32_t"), name="meos_pc_schema_srid",
                        mdbC="Pointcloud_schema_srid"),
                   dict(_fn("double"), name="nad_tgeo_tgeo", mdbC="Nad_tgeo_tgeo")]}
        idl, n, unstated = attach_null_result(idl, src)
        self.assertEqual((2, []), (n, unstated))
        srid, nad = (f["shape"] for f in idl["functions"])
        self.assertEqual(("invalid", {"op": "==", "value": 1000001}),
                         (srid["noAnswer"], srid["noAnswerTest"]))
        self.assertEqual(("negative", {"op": "<", "value": 0}),
                         (nad["noAnswer"], nad["noAnswerTest"]))


if __name__ == "__main__":
    unittest.main()
