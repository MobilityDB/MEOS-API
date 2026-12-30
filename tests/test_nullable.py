"""Regression tests for parser/nullable.py.

Nullability is read from the C Doxygen (the source of truth), the `@nullable` tag
inside a `@param` entry, and folded into each function's ``shape.nullable`` for
the params that actually exist on the IDL function. A description naming NULL in
prose states nothing.

Plain unittest, no pytest dependency; writes a tiny synthetic source tree.
"""

import glob
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from parser.nullable import (
    attach_function_docs,
    extract_briefs,
    extract_nullable,
    extract_nullable_elements,
    extract_param_docs,
    merge_nullable,
    merge_nullable_elements,
)

SAMPLE = """
/**
 * @ingroup meos_temporal_inout
 * @brief Return the MF-JSON representation
 * @param[in] temp Temporal value
 * @param[in] srs Spatial reference system @nullable
 */
char *
temporal_as_mfjson(const Temporal *temp, char *srs)
{
  return NULL;
}

/**
 * @brief Append an instant
 * @param[in] inst Instant
 * @param[in] maxt Maximum time interval @nullable
 * @param[in] interp Interpolation
 */
Temporal *
temporal_append_tinstant(const TInstant *inst, const Interval *maxt, int interp)
{
  return NULL;
}

/**
 * @brief Dissolve the parts of a geometry
 * @param[in] geom Geometry, may be `NULL`
 * @param[out] dissolved The dissolved geometry, or NULL where nothing dissolves
 */
bool
geom_dissolve(const LWGEOM *geom, LWGEOM **dissolved)
{
  return false;
}

/**
 * @brief Replace a value at a path
 * @param[in] jb JSONB value
 * @param[in] newjb New value @nullable
 * @param[in] handle_null Null value treatment, one of the four names the
 * function accepts @nullable
 * @param[in] create When true, create the missing key
 * @nullable create
 * @param[out] count Number of values @nullable
 */
#if MEOS
Jsonb *
jsonb_set_lax(const Jsonb *jb, const Jsonb *newjb, const text *handle_null,
  bool create, int *count)
{
  return NULL;
}
#endif /* MEOS */

/**
 * @brief Extract the value at a path
 * @param[in] jb JSONB value
 * @param[in] path_elems Array of keys, the path to
 * the value @nullable_elements
 * @param[in] keys Array of keys @nullable @nullable_elements
 * @param[in] path_len Number of elements in the array
 */
Jsonb *
jsonb_extract_path(const Jsonb *jb, text **path_elems, text **keys, int path_len)
{
  return NULL;
}
"""


class NullableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        src = Path(self.tmp.name) / "src"
        src.mkdir()
        (src / "sample.c").write_text(SAMPLE)
        (Path(self.tmp.name) / "include").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_extracts_only_tagged_params(self):
        nul = extract_nullable(self.tmp.name)
        self.assertEqual(nul["temporal_as_mfjson"], ["srs"])
        self.assertEqual(nul["temporal_append_tinstant"], ["maxt"])
        # `temp`, `inst`, `interp` carry no tag -> not nullable
        self.assertNotIn("temp", nul["temporal_as_mfjson"])

    def test_prose_naming_null_states_nothing(self):
        """A description naming NULL without the tag, as
        #test_extracts_only_tagged_params reads the tag."""
        nul = extract_nullable(self.tmp.name)
        self.assertNotIn("geom_dissolve", nul)

    def test_reads_the_tag_inside_the_param_entry(self):
        """The @nullable tag on its continuation line, behind a guard and on an
        output, as #test_extracts_only_tagged_params reads it on one line."""
        nul = extract_nullable(self.tmp.name)
        # On the entry's line and on its continuation line, behind an `#if MEOS`
        # guard, and on an output a caller may pass as NULL
        self.assertEqual(nul["jsonb_set_lax"], ["newjb", "handle_null", "count"])
        # A line opening with @nullable qualifies no entry
        self.assertNotIn("create", nul["jsonb_set_lax"])
        self.assertNotIn("jb", nul["jsonb_set_lax"])

    def test_the_meos_twin_documents_a_function_defined_twice(self):
        """A function defined in the file the extension compiles and in its MEOS
        twin keeps the twin's brief, whichever file the filesystem lists first, as
        #test_briefs_read_the_brief_of_each_block reads the brief of one block."""
        src = Path(self.tmp.name) / "src"
        block = "/**\n * @brief {}\n */\nbool\nroute_exists(int64 rid)\n{{\n}}\n"
        (src / "ways.c").write_text(block.format("Return true if the edge table contains a route"))
        (src / "ways_meos.c").write_text(block.format("Return true if the ways cache contains a route"))
        real_glob = glob.glob
        for listed in (sorted, lambda files: sorted(files, reverse=True)):
            with (
                self.subTest(listed=listed),
                mock.patch(
                    "parser.outparam.glob.glob", lambda pattern, listed=listed, **kw: listed(real_glob(pattern, **kw))
                ),
            ):
                self.assertEqual(
                    extract_briefs(self.tmp.name)["route_exists"], "Return true if the ways cache contains a route"
                )

    def test_param_docs_leave_out_the_tag(self):
        """The description #test_extracts_only_tagged_params reads, without the
        tag, and without the ``*`` of the line it continues on."""
        docs = extract_param_docs(self.tmp.name)
        self.assertEqual(docs["jsonb_set_lax"]["newjb"], "New value")
        self.assertEqual(
            docs["jsonb_set_lax"]["handle_null"],
            "Null value treatment, one of the four names the function accepts",
        )

    def test_reads_the_arrays_whose_elements_may_be_null(self):
        """The @nullable_elements tag, on a continuation line and beside @nullable,
        which it does not state, as #test_reads_the_tag_inside_the_param_entry reads
        @nullable."""
        self.assertEqual(extract_nullable_elements(self.tmp.name), {"jsonb_extract_path": ["path_elems", "keys"]})
        self.assertEqual(extract_nullable(self.tmp.name)["jsonb_extract_path"], ["keys"])
        docs = extract_param_docs(self.tmp.name)["jsonb_extract_path"]
        self.assertNotIn("@nullable_elements", docs["path_elems"])
        self.assertEqual(docs["keys"], "Array of keys")

    def test_states_nullable_elements_on_the_parameter(self):
        """The field on the parameters of the signature alone, as
        #test_merge_only_existing_params holds shape.nullable to them."""
        idl = {"functions": [{"name": "jsonb_extract_path", "params": [{"name": "jb"}, {"name": "path_elems"}]}]}
        idl, n = merge_nullable_elements(idl, self.tmp.name)
        self.assertEqual(
            idl["functions"][0]["params"], [{"name": "jb"}, {"name": "path_elems", "nullableElements": True}]
        )
        self.assertEqual(n, 1)

    def test_merge_only_existing_params(self):
        idl = {
            "functions": [
                {"name": "temporal_as_mfjson", "params": [{"name": "temp"}, {"name": "srs"}]},
                # function whose nullable param is NOT in its IDL signature
                {"name": "temporal_append_tinstant", "params": [{"name": "inst"}]},
            ]
        }
        idl, n = merge_nullable(idl, self.tmp.name)
        self.assertEqual(idl["functions"][0]["shape"]["nullable"], ["srs"])
        # maxt absent from the IDL params -> not added
        self.assertNotIn("shape", idl["functions"][1])
        self.assertEqual(n, 1)

    def test_briefs_read_the_brief_of_each_block(self):
        """The @brief of the blocks #test_param_docs_leave_out_the_tag reads, one per
        function, ending before the first @param."""
        briefs = extract_briefs(self.tmp.name)
        self.assertEqual(briefs["temporal_as_mfjson"], "Return the MF-JSON representation")
        self.assertEqual(briefs["jsonb_set_lax"], "Replace a value at a path")
        self.assertEqual(len(briefs), 5)

    def test_function_docs_keep_a_doc_the_meta_states(self):
        idl = {
            "functions": [
                {"name": "temporal_as_mfjson", "params": []},
                {"name": "geom_dissolve", "params": [], "doc": "From the meta"},
                {"name": "not_in_the_sources", "params": []},
            ]
        }
        idl, n = attach_function_docs(idl, self.tmp.name)
        self.assertEqual(idl["functions"][0]["doc"], "Return the MF-JSON representation")
        self.assertEqual(idl["functions"][1]["doc"], "From the meta")
        self.assertNotIn("doc", idl["functions"][2])
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
