"""Regression tests for the header set the catalog states.

MEOS installs the per-type headers pg_*.h of its vendored PostgreSQL base types and not the
internal umbrella pgtypes.h the library is built against. That umbrella declares the
`pg_`-prefixed twins (`pg_date_in` beside the public `date_in`) through which the PostgreSQL
extension build reaches the names PostgreSQL also owns, and helpers only pgtypes and MEOS call.
#_public_pgtypes_headers of run.py reads the pg_*.h set alone, so no catalog entry comes from
pgtypes.h and every binding projects the clean names.

The class mirrors #CatalogEnumNameTests of tests/test_stand_in_headers.py: it reads the
generated IDL and skips where there is none; run ``python run.py`` first.
"""
import json
import unittest
from pathlib import Path

IDL = Path(__file__).resolve().parents[1] / "output" / "meos-idl.json"


class InstalledHeaderTests(unittest.TestCase):
    def setUp(self):
        if not IDL.exists():
            self.skipTest(f"{IDL} not generated; run `python run.py` first")
        self.idl = json.loads(IDL.read_text())

    def test_no_entry_comes_from_the_internal_umbrella(self):
        for section in ("functions", "structs", "enums", "macros"):
            files = {x.get("file") for x in self.idl.get(section, [])}
            self.assertNotIn("pgtypes.h", files, section)

    def test_the_base_types_keep_their_clean_names(self):
        names = {f["name"] for f in self.idl["functions"]}
        for clean in ("date_in", "timestamptz_in", "interval_cmp"):
            self.assertIn(clean, names)
            self.assertNotIn(f"pg_{clean}", names)

    def test_every_parsed_entry_states_the_path_it_is_included_by(self):
        # `include` is the header's path under the parsed tree, whose last part is `file`
        for section in ("functions", "structs", "enums", "callbacks"):
            for x in self.idl.get(section, []):
                self.assertIn("include", x, f"{section} {x['name']}")
                self.assertEqual(Path(x["include"]).name, x["file"], x["name"])

    def test_a_header_installed_in_a_subdirectory_is_included_by_its_path(self):
        fns = {f["name"]: f for f in self.idl["functions"]}
        if "meos_pc_point_serialize" not in fns:
            self.skipTest("the catalog was generated without POINTCLOUD")
        self.assertEqual(fns["meos_pc_point_serialize"]["include"], "pointcloud/pgsql_compat.h")
        self.assertEqual(fns["temporal_out"]["include"], "meos.h")


class IncludeOfTests(unittest.TestCase):
    """#_include_of of parser/extractors.py, over a header tree of its own."""

    def setUp(self):
        import tempfile
        from parser import families
        self.families = families
        self.saved = families.headers_dir()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "include"
        (self.root / "pointcloud").mkdir(parents=True)
        families.use_headers_dir(self.root)

    def tearDown(self):
        self.families.use_headers_dir(self.saved)
        self.tmp.cleanup()

    def test_a_header_under_the_tree_is_included_by_its_path_under_it(self):
        from parser.extractors import _include_of
        self.assertEqual(_include_of(str(self.root / "meos.h")), "meos.h")
        self.assertEqual(_include_of(str(self.root / "pointcloud" / "pgsql_compat.h")),
                         "pointcloud/pgsql_compat.h")

    def test_a_header_outside_the_tree_is_included_by_its_name(self):
        from parser.extractors import _include_of
        outside = Path(self.tmp.name) / "pgtypes" / "pg_date.h"
        self.assertEqual(_include_of(str(outside)), "pg_date.h")


if __name__ == "__main__":
    unittest.main()
