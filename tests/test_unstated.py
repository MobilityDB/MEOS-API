"""The catalog states every SQL function users call (#unstated_signatures of
parser/unstated.py), and the classes of the functions it leaves out are read from their
declarations (section 5.6 of MobilityDB's doc/specs/meos-naming.md). The reading of the
declarations is checked over a SQL text of its own and the whole set over the sources the
catalog comes from, as #CoverageGateTests checks the coverage of the catalog."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from parser.unstated import left_out, unstated_signatures

_CATALOG = ROOT / "output" / "meos-idl.json"
_MDB = os.environ.get("MDB_SRC_ROOT")

SQL = """
CREATE FUNCTION tint_in(cstring, oid, integer) RETURNS tint
  AS 'MODULE_PATHNAME', 'Temporal_in' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE TYPE tint (input = tint_in);
CREATE FUNCTION getValue(tint) RETURNS integer
  AS 'MODULE_PATHNAME', 'Tinstant_value' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION getValue(tfloat) RETURNS float
  AS 'MODULE_PATHNAME', 'Tinstant_value' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
/* CREATE FUNCTION getValue(tbool) RETURNS boolean AS 'MODULE_PATHNAME', 'Tinstant_value'; */
"""


class UnstatedTests(unittest.TestCase):
    def check(self, sqlargs):
        """The gaps of SQL against a catalog stating getValue over each of `sqlargs`."""
        sigs = [{"sqlName": "getValue", "args": [a]} for a in sqlargs]
        idl = {"functions": [{"name": "tinstant_value", "sqlfn": "getValue", "sqlSignatures": sigs}]}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "020_temporal.in.sql").write_text(SQL)
            return unstated_signatures(idl, d)

    def test_a_signature_no_function_states_is_a_gap(self):
        classes, gaps = self.check(["tint"])
        self.assertEqual(gaps, ["getValue(tfloat) -> float"])
        self.assertEqual(classes, {"a function PostgreSQL calls by itself": 1})

    def test_a_catalog_stating_each_signature_has_no_gap(self):
        self.assertEqual(self.check(["tint", "tfloat"])[1], [])

    def test_each_class_is_read_from_the_declaration(self):
        for cls, decl in (
            ("the procedure of an operator", ("tDistanceOpr", ["tint", "tint"], "tfloat", "Tdistance_opr")),
            ("a function PostgreSQL calls by itself", ("tintSupport", ["internal"], "internal", "Support")),
            ("a trigger", ("pointCloudFormatsSync", [], "trigger", None)),
            ("an estimate of the PostgreSQL planner", ("spanSel", ["regclass", "text"], "float", "Span_sel")),
            ("a constructor of a type of PostgreSQL", ("point", ["float", "float"], "point", "Point_constructor")),
            ("an internal function", ("_clip", ["geometry"], "geometry", "Clip")),
        ):
            self.assertEqual(left_out(*decl), cls, decl[0])

    def test_a_function_users_call_is_in_no_class(self):
        for decl in (
            ("point", ["pose"], "geometry", "Pose_point"),
            ("tDistance", ["tint", "tint"], "tfloat", "Tdistance_tnumber_tnumber"),
        ):
            self.assertIsNone(left_out(*decl), decl[0])


@unittest.skipUnless(_MDB and _CATALOG.exists(), "needs MDB_SRC_ROOT and output/meos-idl.json")
class CatalogStatesEveryUserFunctionTests(unittest.TestCase):
    def test_no_function_users_call_is_missing(self):
        classes, gaps = unstated_signatures(json.loads(_CATALOG.read_text()), Path(_MDB) / "mobilitydb" / "sql")
        # The classes come from the SQL, so an empty reading of it is no answer
        self.assertGreater(sum(classes.values()), 0)
        self.assertEqual(gaps, [], "SQL functions users call that no function of the catalog states")


if __name__ == "__main__":
    unittest.main()
