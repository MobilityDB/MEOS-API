"""The SQL signature a public @sqlfn's C declaration gives when MobilityDB creates no SQL
function of the name (#attach_declared_signatures of parser/sqlfn.py)."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from parser.sqlfn import attach_declared_signatures

SPEC = {
    "name": "PCDimensionSpec",
    "fields": [
        {"name": "name", "canonical": "const char *", "sqlName": "dim_name"},
        {"name": "description", "canonical": "const char *", "sqlName": "description", "nullable": True},
        {"name": "position", "canonical": "int32_t", "sqlName": "dim_no"},
        {"name": "interpretation", "canonical": "const char *", "sqlName": "interpretation"},
        {"name": "scale", "canonical": "double", "sqlName": "dim_scale"},
        {"name": "offset", "canonical": "double", "sqlName": "dim_offset"},
        {"name": "active", "canonical": "bool", "sqlName": "active"},
    ],
}

REGISTER = {
    "name": "meos_pc_schema_register_dims",
    "api": "public",
    "sqlfn": "pointCloudSchemaRegister",
    "returnType": {"c": "bool", "canonical": "bool"},
    "params": [
        {"name": "pcid", "canonical": "uint32_t"},
        {"name": "srid", "canonical": "int32_t"},
        {"name": "compression", "canonical": "const char *"},
        {"name": "dims", "canonical": "const PCDimensionSpec *"},
        {"name": "ndims", "canonical": "int"},
    ],
    "shape": {
        "inputArrays": [
            {
                "param": "dims",
                "lengthFrom": {"kind": "param", "name": "ndims"},
                "element": {"c": "PCDimensionSpec", "canonical": "PCDimensionSpec"},
            }
        ]
    },
}


def derive(*functions, struct=SPEC):
    idl = {"functions": [copy.deepcopy(f) for f in functions], "structs": [copy.deepcopy(struct)]}
    idl, n = attach_declared_signatures(idl)
    return idl["functions"], n


class DeclaredSignatureTest(unittest.TestCase):
    def test_the_registration_takes_its_dimensions_as_one_array_of_rows(self):
        (f,), n = derive(REGISTER)
        self.assertEqual(n, 1)
        self.assertEqual(
            f["sqlSignatures"],
            [
                {
                    "args": ["integer", "integer", "text", "PCDimensionSpec[]"],
                    "ret": "boolean",
                    "fromDeclaration": True,
                    "inputShape": {"3": {"values": "dims", "count": "ndims"}},
                }
            ],
        )

    def test_a_signature_read_from_sql_stays(self):
        stated = dict(REGISTER, sqlSignatures=[{"args": ["integer"], "ret": "boolean"}])
        (f,), n = derive(stated)
        self.assertEqual(n, 0)
        self.assertEqual(f["sqlSignatures"], [{"args": ["integer"], "ret": "boolean"}])

    def test_a_field_without_its_sql_name_states_none(self):
        unnamed = dict(SPEC, fields=SPEC["fields"][:-1] + [{"name": "active", "canonical": "bool"}])
        (f,), n = derive(REGISTER, struct=unnamed)
        self.assertEqual(n, 0)
        self.assertNotIn("sqlSignatures", f)

    def test_a_type_of_two_sql_types_states_none(self):
        cast = {
            "name": "geom_to_geog",
            "api": "public",
            "sqlfn": "geography",
            "returnType": {"c": "GSERIALIZED *", "canonical": "GSERIALIZED *"},
            "params": [{"name": "geom", "canonical": "const GSERIALIZED *"}],
        }
        (f,), n = derive(cast)
        self.assertEqual(n, 0)
        self.assertNotIn("sqlSignatures", f)

    def test_an_internal_function_states_none(self):
        (f,), n = derive(dict(REGISTER, api="internal"))
        self.assertEqual(n, 0)
        self.assertNotIn("sqlSignatures", f)


if __name__ == "__main__":
    unittest.main()
