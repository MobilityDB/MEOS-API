"""Regression tests for the ``family`` classification in parser/extractors.py.

Every IDL function/struct/enum carries a ``family`` field derived from the
declaring header: the ``meos/include/<family>/`` subdirectory (or the top-level
``meos_<family>.h`` public header) names the optional type family, and
everything else — the temporal core, the base geo/tpoint types, the shared
top-level headers — is ``CORE``. A binding gates a family in or out purely by
this field, so an edge build can drop unused families (e.g. POINTCLOUD) to
shrink its footprint.

The set of families is the catalog's own ``families`` field, read from
MobilityDB's ``if(ALL) foreach`` list, so these tests cover a family added
there without being edited. They assert each family is populated, that
representative symbols land in the right family, and that CORE stays the
base. Plain unittest, no pytest dependency.

The IDL is generated, not committed; run ``python run.py`` first.
"""

import json
import unittest
from pathlib import Path

IDL = Path(__file__).resolve().parents[1] / "output" / "meos-idl.json"


class FamilyClassificationTests(unittest.TestCase):
    def setUp(self):
        if not IDL.exists():
            self.skipTest(f"{IDL} not generated; run `python run.py` first")
        idl = json.loads(IDL.read_text())
        self.functions = idl["functions"]
        self.by_name = {f["name"]: f for f in self.functions}
        # The catalog publishes the families it was built from, read out of
        # MobilityDB's own `ALL` list; restating them here is what let RASTER
        # and S2CELL go unclassified while every hand copy still looked right.
        self.optional_families = set(idl["families"])

    def _family(self, name):
        self.assertIn(name, self.by_name, f"{name} missing from IDL")
        return self.by_name[name]["family"]

    def test_every_record_carries_a_family(self):
        for f in self.functions:
            self.assertIn("family", f, f"{f['name']} has no family")

    def test_representative_symbols_land_in_their_family(self):
        cases = {
            "cbuffer_out": "CBUFFER",
            "npoint_out": "NPOINT",
            "pose_out": "POSE",
            "trgeometry_out": "RGEO",
            "eintersects_trgeometry_geo": "RGEO",
            "h3index_out": "H3",
            "pcpoint_hex_out": "POINTCLOUD",
            "jsonb_in": "JSON",
            "tquadbin_in": "QUADBIN",
        }
        for name, family in cases.items():
            self.assertEqual(self._family(name), family, name)

    def test_core_symbols_are_core(self):
        # temporal core + base geo/tpoint stay CORE (never an optional family).
        for name in ("temporal_eq", "tint_values", "stbox_out", "set_out"):
            self.assertEqual(self._family(name), "CORE", name)

    def test_each_optional_family_is_populated(self):
        # Hard guard: a healthy full-surface IDL populates every family the build
        # enabled; an empty one means the header layout or the classifier
        # regressed, or that a family MobilityDB added is reaching the catalog as
        # CORE. RASTER needs the postgis_raster extension to be on the build
        # path, so its absence is a build fact rather than a classifier one.
        present = {f["family"] for f in self.functions}
        for family in self.optional_families - {"RASTER"}:
            self.assertIn(family, present, f"{family} unpopulated — classifier regression?")

    def test_family_guard_outranks_the_declaring_header(self):
        # A family's declarations do not all live in the family's own header: a
        # shared header carries some under `#if <FAMILY>`, which MobilityDB
        # compiles out when the family is off. The path says meos.h, so a
        # path-only classifier calls them CORE and a consumer gating on this
        # field emits them into a build whose headers never declared them and
        # whose library never defined them. These sit under `#if POINTCLOUD` in
        # meos.h and meos_catalog.h; the control beside them is unguarded and
        # stays CORE, so the test fails if the guard is read too widely as well
        # as if it is not read at all.
        for name in (
            "rtree_create_tpcbox",
            "sptree_create_tpcbox",
            "meos_initialize_pointcloud",
            "pointcloud_basetype",
        ):
            self.assertEqual(self._family(name), "POINTCLOUD", name)
        for name in ("sptree_create_stbox", "sptree_create_tbox"):
            self.assertEqual(self._family(name), "CORE", name)

    def test_families_are_known_labels(self):
        # The field's vocabulary is CORE plus the published list; anything else
        # means the classifier named a family the build never had.
        known = self.optional_families | {"CORE"}
        for f in self.functions:
            self.assertIn(f["family"], known, f"{f['name']}: unknown family {f['family']}")


if __name__ == "__main__":
    unittest.main()
