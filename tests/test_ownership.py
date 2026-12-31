"""Regression tests for parser/ownership.py, laid out as #NullableTests of
tests/test_nullable.py: a tiny synthetic source tree and plain unittest.

The ownership of a MEOS value is read from what MEOS states (#attach_ownership): a
``const`` pointer result is borrowed and any other pointer result is the caller's; the
``@freed`` tag inside a ``@param`` entry marks the argument a call frees, which makes a
one-pointer ``void`` function the releaser of its type (#releasers); ``@param[in,out]``
marks an argument the result replaces, when the result has its type, and one the call
modifies otherwise (#extract_param_directions). The sample functions name no MEOS
function: each is the smallest declaration stating one case.
"""

import copy
import tempfile
import unittest
from pathlib import Path

from parser.nullable import extract_param_docs
from parser.ownership import attach_output_ownership, attach_ownership

SAMPLE = """
/**
 * @ingroup meos_temporal
 * @brief Free a tree
 * @param[in] tree Tree @freed
 */
void
tree_free(Tree *tree)
{
}

/**
 * @ingroup meos_temporal
 * @brief Free an array of values
 * @param[in] arr Array @nullable @freed
 * @param[in] count Number of elements
 */
void
value_arr_free(Value *arr, int count)
{
}

/**
 * @ingroup meos_temporal
 * @brief Destroy a list
 * @param[in] list List @freed
 */
void
list_destroy(List *list)
{
}

/**
 * @ingroup meos_temporal
 * @brief Destroy a list and its elements
 * @param[in] list List @freed
 */
void
list_destroy_all(List *list)
{
}

/**
 * @ingroup meos_temporal
 * @brief Free the summary of an array of numbers
 * @param[in] summary Summary @freed
 */
void
number_summary_free(Summary *summary)
{
}

/**
 * @ingroup meos_temporal
 * @brief Free the summary of an array of points
 * @param[in] summary Summary @freed
 */
void
point_summary_free(Summary *summary)
{
}

/**
 * @ingroup meos_temporal
 * @brief Build a tree
 */
Tree *
tree_make(void)
{
}

/**
 * @ingroup meos_temporal
 * @brief Name a type
 */
const char *
type_name(int type)
{
}

/**
 * @ingroup meos_temporal
 * @brief Make a list
 */
List *
list_make(void)
{
}

/**
 * @ingroup meos_temporal_agg
 * @brief Transition function
 * @param[in,out] state State
 * @param[in] temp Value
 */
State *
value_transfn(State *state, const Temporal *temp)
{
}

/**
 * @ingroup meos_temporal_agg
 * @brief Close a walk
 * @param[in,out] state State
 * @param[out] count Number of elements
 */
Temporal **
walk_close(State *state, int *count)
{
}

/**
 * @ingroup meos_temporal_agg
 * @brief Final function
 * @param[in] state State @freed
 */
Temporal *
value_finalfn(State *state)
{
}

/**
 * @ingroup meos_temporal
 * @brief Append an instant to a value
 * @param[in,out] temp Value @freed{expand}
 * @param[in] inst Instant
 * @param[in] expand True when reserving space
 */
Temporal *
value_append(Temporal *temp, const Instant *inst, bool expand)
{
}

/**
 * @ingroup meos_temporal
 * @brief Append an instant to a sequence
 * @param[in,out] seq Sequence @freed{expand}
 * @param[in] expand True when reserving space
 */
Temporal *
sequence_append(Sequence *seq, bool expand)
{
}

/**
 * @ingroup meos_temporal
 * @brief Close a file
 * @param[in] file File @freed{last}
 * @param[in] last True for its last reader
 */
void
file_close(File *file, bool last)
{
}

/**
 * @ingroup meos_temporal
 * @brief Open a file
 */
File *
file_open(void)
{
}

/**
 * @ingroup meos_misc
 * @brief Return the context of the thread
 * @return The context of the thread, which the library destroys @borrowed
 * @note A block in the shape of #value_finalfn's, whose result the library keeps
 */
Context *
library_context(void)
{
}

/**
 * @ingroup meos_temporal
 * @brief Open a cursor over a tree
 * @param[in] tree Tree the cursor reads until it is closed @borrowed
 * @param[in] query Query, copied into the cursor
 */
Cursor *
cursor_open(const Tree *tree, const Box *query)
{
}
"""


def _param(name, ctype):
    """A catalog parameter entry, as the parser writes one."""
    return {"name": name, "cType": ctype, "canonical": ctype}


def _function(name, ret, params):
    """A catalog function entry as the parser writes one when ownership is attached,
    before enrich_idl gives it its api."""
    return {"name": name, "returnType": {"c": ret, "canonical": ret}, "params": params}


IDL = {
    "functions": [
        _function("tree_free", "void", [_param("tree", "Tree *")]),
        _function("value_arr_free", "void", [_param("arr", "Value *"), _param("count", "int")]),
        _function("list_destroy", "void", [_param("list", "List *")]),
        _function("list_destroy_all", "void", [_param("list", "List *")]),
        _function("number_summary_free", "void", [_param("summary", "Summary *")]),
        _function("point_summary_free", "void", [_param("summary", "Summary *")]),
        _function("number_summary_make", "Summary *", []),
        _function("point_summary_make", "Summary *", []),
        _function("summary_merge", "Summary *", []),
        _function("tree_make", "Tree *", []),
        _function("type_name", "const char *", [_param("type", "int")]),
        _function("list_make", "List *", []),
        _function("value_transfn", "State *", [_param("state", "State *"), _param("temp", "const Temporal *")]),
        _function("walk_close", "Temporal **", [_param("state", "State *"), _param("count", "int *")]),
        _function("value_finalfn", "Temporal *", [_param("state", "State *")]),
        _function(
            "value_append",
            "Temporal *",
            [_param("temp", "Temporal *"), _param("inst", "const Instant *"), _param("expand", "bool")],
        ),
        _function("sequence_append", "Temporal *", [_param("seq", "Sequence *"), _param("expand", "bool")]),
        _function("file_close", "void", [_param("file", "File *"), _param("last", "bool")]),
        _function("file_open", "File *", []),
        _function("library_context", "Context *", []),
        _function("cursor_open", "Cursor *", [_param("tree", "const Tree *"), _param("query", "const Box *")]),
    ]
}


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        src = Path(self.tmp.name) / "src"
        src.mkdir()
        (src / "sample.c").write_text(SAMPLE)
        self.idl, self.counts = attach_ownership(copy.deepcopy(IDL), self.tmp.name)
        self.fn = {f["name"]: f for f in self.idl["functions"]}

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, fn, name):
        return next(p for p in self.fn[fn]["params"] if p["name"] == name)

    def test_a_const_result_is_borrowed_and_another_is_the_callers(self):
        self.assertEqual(self.fn["type_name"]["ownership"], "borrowed")
        self.assertEqual(self.fn["tree_make"]["ownership"], "caller")
        self.assertNotIn("ownership", self.fn["tree_free"])

    def test_a_result_tagged_borrowed_is_borrowed(self):
        """A non-const result whose @return entry ends with @borrowed, beside
        #test_a_const_result_is_borrowed_and_another_is_the_callers."""
        self.assertEqual(self.fn["library_context"]["ownership"], "borrowed")
        self.assertNotIn("release", self.fn["library_context"])

    def test_a_type_is_released_by_its_single_freed_void_function(self):
        self.assertEqual(self.fn["tree_make"]["releasedBy"], "tree_free")
        self.assertNotIn("releasedBy", self.fn["type_name"])

    def test_a_type_with_two_releasers_states_none(self):
        self.assertNotIn("releasedBy", self.fn["list_make"])
        self.assertEqual(self.counts["several"]["List *"], ["list_destroy", "list_destroy_all"])

    def test_a_type_each_family_frees_is_released_by_the_function_of_the_family(self):
        """The releasers of two families, beside #test_a_type_with_two_releasers_states_none,
        whose releasers do different things."""
        for family in ("number", "point"):
            made = self.fn[f"{family}_summary_make"]
            self.assertEqual(made["releasedBy"], f"{family}_summary_free")
            self.assertEqual(made["release"], f"{family}_summary_free")
        # A result of neither family states none
        self.assertNotIn("releasedBy", self.fn["summary_merge"])
        self.assertNotIn("release", self.fn["summary_merge"])
        self.assertNotIn("Summary *", self.counts["several"])

    def test_a_freed_argument_beside_a_count_still_names_the_releaser(self):
        self.assertEqual(self.entry("value_arr_free", "arr")["ownership"], "freed")
        self.assertNotIn("ownership", self.entry("value_arr_free", "count"))

    def test_an_inout_argument_of_the_result_type_is_replaced(self):
        self.assertEqual(self.entry("value_transfn", "state")["ownership"], "replaced")
        self.assertNotIn("ownership", self.entry("value_transfn", "temp"))

    def test_an_inout_argument_of_another_type_is_mutated(self):
        self.assertEqual(self.entry("walk_close", "state")["ownership"], "mutated")

    def test_a_freed_argument_of_a_function_with_a_result_is_freed(self):
        self.assertEqual(self.entry("value_finalfn", "state")["ownership"], "freed")
        self.assertEqual(self.fn["value_finalfn"]["ownership"], "caller")

    def test_an_argument_replaced_on_a_bool_parameter_names_it(self):
        """The conditional tag beside #test_an_inout_argument_of_the_result_type_is_replaced,
        for a result of the argument's type and for one of its general type."""
        for fn, arg in (("value_append", "temp"), ("sequence_append", "seq")):
            self.assertEqual(self.entry(fn, arg)["ownership"], "replaced")
            self.assertEqual(self.entry(fn, arg)["ownershipWhen"], "expand")
            self.assertNotIn("ownership", self.entry(fn, "expand"))
        self.assertNotIn("ownershipWhen", self.entry("value_transfn", "state"))
        self.assertEqual(self.counts["conditional"], 3)

    def test_a_function_that_may_keep_its_argument_releases_no_type(self):
        self.assertEqual(self.entry("file_close", "file")["ownership"], "freed")
        self.assertEqual(self.entry("file_close", "file")["ownershipWhen"], "last")
        self.assertNotIn("releasedBy", self.fn["file_open"])

    def test_a_tag_naming_no_bool_parameter_is_refused(self):
        idl = copy.deepcopy(IDL)
        next(f for f in idl["functions"] if f["name"] == "value_append")["params"][2]["canonical"] = "int"
        with self.assertRaisesRegex(ValueError, "value_append"):
            attach_ownership(idl, self.tmp.name)

    def test_the_tag_leaves_the_parameter_description(self):
        docs = extract_param_docs(self.tmp.name)
        self.assertEqual(docs["value_append"]["temp"], "Value")
        self.assertEqual(docs["value_arr_free"]["arr"], "Array")
        self.assertEqual(docs["cursor_open"]["tree"], "Tree the cursor reads until it is closed")

    def test_an_argument_tagged_borrowed_is_borrowed_by_the_result(self):
        self.assertEqual(self.entry("cursor_open", "tree")["ownership"], "borrowed")
        self.assertNotIn("ownership", self.entry("cursor_open", "query"))
        self.assertEqual(self.fn["cursor_open"]["ownership"], "caller")

    def test_a_borrowed_argument_counts_apart_from_borrowed_results(self):
        self.assertEqual(self.counts["borrowedParams"], 1)
        self.assertEqual(self.counts["borrowed"], sum(f.get("ownership") == "borrowed" for f in self.fn.values()))


# Struct bodies a family header keeps, which the installed headers declare opaque.
LAYOUTS = """
struct Pose
{
  int32 vl_len_;        /**< varlena header */
  int8 flags;           /**< flags: no pointer * here */
  double data[];        /**< values */
};

typedef struct
{
  size_t key_size;
  void **elems;         /**< the elements */
} SkipList;

struct Walker
{
  int count;
  int (*step)(int);     /**< a callback */
};
"""


class ReleaseTests(unittest.TestCase):
    """What releases a caller-owned result whole (``release``), on the fixture of
    #OwnershipTests (SAMPLE and IDL) with the struct bodies of a family header beside it."""

    whole = "free"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "src").mkdir()
        (root / "src" / "sample.c").write_text(SAMPLE)
        (root / "include" / "pose").mkdir(parents=True)
        (root / "include" / "pose" / "layouts.h").write_text(LAYOUTS)
        idl = copy.deepcopy(IDL)
        idl["structs"] = [
            {"name": "Pose", "fields": []},
            {"name": "Raster", "fields": []},
            {"name": "Tile", "fields": []},
            {"name": "Span", "fields": [_param("lower", "Datum")]},
            {"name": "Chain", "fields": [_param("next", "Chain *")]},
        ]
        idl["typedefs"] = [{"name": "text", "canonical": "struct varlena"}]
        shaped = _function("span_tiles", "Span *", [_param("count", "int *")])
        shaped["shape"] = {"arrayReturn": True}
        idl["functions"] += [
            _function("pose_make", "Pose *", []),
            _function("skiplist_make", "SkipList *", []),
            _function("walker_make", "Walker *", []),
            _function("raster_make", "Raster *", []),
            _function("raster_copy", "Raster *", [_param("rast", "const Raster *")]),
            _function("tile_make", "Tile *", []),
            _function("tile_copy", "Tile *", [_param("tile", "const Tile *")]),
            _function("tile_mem_size", "int", [_param("tile", "const Tile *")]),
            _function("skiplist_copy", "SkipList *", [_param("list", "const SkipList *")]),
            _function("skiplist_mem_size", "int", [_param("list", "const SkipList *")]),
            _function("span_make", "Span *", []),
            _function("chain_make", "Chain *", []),
            _function("geo_make", "GSERIALIZED *", []),
            _function("context_make", "pj_ctx *", []),
            _function("text_make", "text *", []),
            _function("string_make", "char *", []),
            _function("value_arr_make", "Value *", []),
            _function("anything_make", "void *", []),
            shaped,
        ]
        self.idl, self.counts = attach_ownership(idl, self.tmp.name)
        self.fn = {f["name"]: f for f in self.idl["functions"]}

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_flat_body_the_headers_keep_is_freed(self):
        self.assertEqual(self.fn["pose_make"]["release"], "free")

    def test_a_body_holding_a_pointer_states_no_release(self):
        self.assertNotIn("release", self.fn["skiplist_make"])
        self.assertNotIn("release", self.fn["walker_make"])
        self.assertNotIn("release", self.fn["skiplist_copy"])
        self.assertEqual(self.counts["unreleased"]["SkipList *"], 2)

    def test_a_struct_with_no_body_states_no_release(self):
        self.assertNotIn("release", self.fn["raster_make"])

    def test_a_struct_with_no_body_copied_from_its_flat_image_is_freed(self):
        """A type a ``_copy`` duplicates and a ``_mem_size`` sizes, beside
        #test_a_struct_with_no_body_states_no_release, whose type no function sizes."""
        self.assertEqual(self.fn["tile_make"]["release"], self.whole)
        self.assertEqual(self.fn["tile_copy"]["release"], self.whole)
        self.assertNotIn("release", self.fn["raster_copy"])

    def test_catalog_fields_decide_a_struct_the_headers_do_not_hold(self):
        self.assertEqual(self.fn["span_make"]["release"], "free")
        self.assertNotIn("release", self.fn["chain_make"])

    def test_a_varlena_or_a_scalar_buffer_is_freed(self):
        """A type the catalog's typedefs resolve to a varlena or a scalar, beside
        #test_a_flat_body_the_headers_keep_is_freed."""
        self.assertEqual(self.fn["text_make"]["release"], "free")
        self.assertEqual(self.fn["string_make"]["release"], "free")

    def test_a_type_meos_states_nothing_of_states_no_release(self):
        """A library's own type with no body, layout or typedef in MEOS, beside
        #test_a_struct_with_no_body_states_no_release."""
        self.assertNotIn("release", self.fn["geo_make"])
        self.assertNotIn("release", self.fn["context_make"])

    def test_a_releaser_taking_the_pointer_alone_releases(self):
        self.assertEqual(self.fn["tree_make"]["release"], "tree_free")

    def test_a_releaser_taking_a_count_states_no_release(self):
        self.assertEqual(self.fn["value_arr_make"]["releasedBy"], "value_arr_free")
        self.assertNotIn("release", self.fn["value_arr_make"])

    def test_an_array_or_a_void_pointer_states_no_release(self):
        self.assertNotIn("release", self.fn["span_tiles"])
        self.assertNotIn("release", self.fn["walk_close"])
        self.assertNotIn("release", self.fn["anything_make"])

    def test_a_borrowed_result_states_no_release(self):
        self.assertNotIn("release", self.fn["type_name"])

    def test_a_value_written_through_a_pointer_is_the_callers(self):
        """The value of an output parameter is released as the result of its type is, beside
        #test_a_flat_body_the_headers_keep_is_freed."""
        written = {
            "pose": ("Pose **", self.whole),
            "tree": ("Tree **", "tree_free"),
            "list": ("SkipList **", None),
            "name": ("const char **", None),
            "count": ("int *", None),
            "values": ("double **", None),
        }
        params = [_param(name, ctype) for name, (ctype, _) in written.items()]
        fn = _function("value_n", "bool", [*params, _param("input", "Pose **")])
        fn["shape"] = {"outParams": list(written), "outputArrays": [{"param": "values"}]}
        idl, count = attach_output_ownership({**self.idl, "functions": [*self.idl["functions"], fn]}, self.tmp.name)
        entry = {p["name"]: p for p in fn["params"]}
        self.assertEqual(count, 3)
        owned = [name for name, p in entry.items() if p.get("ownership") == "caller"]
        self.assertEqual(owned, ["pose", "tree", "list"])
        self.assertEqual({n: entry[n].get("release") for n in written}, {n: r for n, (_, r) in written.items()})
        self.assertEqual(entry["tree"]["releasedBy"], "tree_free")


WHOLE = """
/**
 * @ingroup meos_setup
 * @brief Free memory that MEOS allocated
 * @param[in] ptr Memory to free @freed
 */
void
mem_free(void *ptr)
{
}
"""


class WholeReleaserTests(ReleaseTests):
    """The fixture of #ReleaseTests with a function freeing any memory MEOS returns, a
    one-pointer ``void`` function whose ``void *`` argument is ``@freed``, as #meos_free is."""

    whole = "mem_free"

    def setUp(self):
        global SAMPLE
        kept = SAMPLE
        SAMPLE = SAMPLE + WHOLE
        IDL["functions"].append(_function("mem_free", "void", [_param("ptr", "void *")]))
        try:
            super().setUp()
        finally:
            SAMPLE = kept
            IDL["functions"].pop()

    def test_a_flat_body_the_headers_keep_is_freed(self):
        self.assertEqual(self.fn["pose_make"]["release"], "mem_free")

    def test_catalog_fields_decide_a_struct_the_headers_do_not_hold(self):
        self.assertEqual(self.fn["span_make"]["release"], "mem_free")
        self.assertNotIn("release", self.fn["chain_make"])

    def test_a_varlena_or_a_scalar_buffer_is_freed(self):
        self.assertEqual(self.fn["text_make"]["release"], "mem_free")
        self.assertEqual(self.fn["string_make"]["release"], "mem_free")
        self.assertEqual(self.counts["free"], 6)

    def test_it_releases_no_type_of_its_own(self):
        """A ``void *`` result is no value of one allocation, and the function freeing any
        memory is no releaser of it."""
        self.assertNotIn("releasedBy", self.fn["anything_make"])
        self.assertNotIn("release", self.fn["anything_make"])

    def test_its_argument_is_freed(self):
        self.assertEqual(self.fn["mem_free"]["params"][0]["ownership"], "freed")

    def test_a_named_releaser_still_releases_its_type(self):
        self.assertEqual(self.fn["tree_make"]["release"], "tree_free")


if __name__ == "__main__":
    unittest.main()
