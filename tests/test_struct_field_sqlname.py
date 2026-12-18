"""The SQL name of a structure's field, from `@sqlname` (#_sql_name of parser/extractors.py)."""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import clang.cindex

from parser.extractors import _sql_name, extract_struct
from parser.parser import _clang_extra_args

HEADER = """
typedef struct
{
  const char *name;           /**< Dimension name @sqlname dim_name */
  const char *description;    /**< Dimension description @nullable @sqlname description */
  int position;               /**< Position within the schema, from 1 @sqlname dim_no */
  double scale;               /**< Factor a stored value is multiplied by */
} PCDimensionSpec;
"""


class SqlNameTest(unittest.TestCase):

    def test_the_tag_names_the_field(self):
        self.assertEqual(_sql_name("/**< Position, from 1 @sqlname dim_no */"), "dim_no")

    def test_the_tag_after_another_tag(self):
        self.assertEqual(_sql_name("/**< Description @nullable @sqlname description */"),
                         "description")

    def test_no_tag_no_name(self):
        self.assertIsNone(_sql_name("/**< Factor a stored value is multiplied by */"))
        self.assertIsNone(_sql_name(None))

    def test_a_struct_states_the_sql_name_of_each_tagged_field(self):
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
        self.assertEqual({n: f.get("sqlName") for n, f in fields.items()},
                         {"name": "dim_name", "description": "description",
                          "position": "dim_no", "scale": None})
        self.assertNotIn("sqlName", fields["scale"])


if __name__ == "__main__":
    unittest.main()
