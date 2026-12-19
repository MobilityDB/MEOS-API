"""A structure's field that may hold NULL, from `@nullable` (#extract_struct of parser/extractors.py)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import clang.cindex

from parser.extractors import extract_struct
from parser.families import all_families
from parser.parser import _clang_extra_args

HEADER = """
typedef struct
{
  const char *name;           /**< Dimension name, unique within the schema */
  const char *description;    /**< Dimension description @nullable */
  void *root;                 /**< Root node, or @p NULL when empty @nullable */
  int nullableish;            /**< A count named after no tag, @nullables is not one */
} PCDimensionSpec;
"""


class FieldNullableTest(unittest.TestCase):
    """The extraction reads the families of a checkout, so a stand-in one serves, as the
    checkout stub of #StaticFunctionTests of tests/test_stand_in_headers.py does."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "CMakeLists.txt").write_text(
            "if(ALL)\n  foreach(_family POINTCLOUD)\n  endforeach()\nendif()\n")
        self.saved = os.environ.get("MDB_SRC_ROOT")
        os.environ["MDB_SRC_ROOT"] = str(self.root)
        all_families.cache_clear()

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("MDB_SRC_ROOT", None)
        else:
            os.environ["MDB_SRC_ROOT"] = self.saved
        all_families.cache_clear()


    def test_a_struct_states_each_field_tagged_nullable(self):
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "meos_pointcloud.h"
            h.write_text(HEADER)
            tu = clang.cindex.Index.create().parse(
                str(h), args=["-x", "c", "-std=c11"] + _clang_extra_args(),
                options=clang.cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD)
            node = next(c for c in tu.cursor.get_children()
                        if c.kind == clang.cindex.CursorKind.TYPEDEF_DECL
                        and c.spelling == "PCDimensionSpec"
                        ).underlying_typedef_type.get_declaration()
            fields = {f["name"]: f for f in extract_struct(node)["fields"]}
        self.assertEqual({n: f.get("nullable") for n, f in fields.items()},
                         {"name": None, "description": True, "root": True,
                          "nullableish": None})
        self.assertNotIn("nullable", fields["name"])


if __name__ == "__main__":
    unittest.main()
