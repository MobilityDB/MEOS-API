"""Regression tests for parser/shapeinfer.py.

The inferer derives array-output shape from the C signatures, replacing the
hand-maintained meta stub.  The discriminator is the *count* parameter's form:

* a written-back out-array pairs with a by-pointer ``int *count`` (the callee
  fills the length) -> ``outputArrays`` + ``arrayReturn.lengthFrom``
* a read-only in-array pairs with a by-value ``int count`` -> ``inputArrays``

Plain unittest, no pytest dependency; fully synthetic IDL, no build artifacts.
"""

import unittest

from parser.shapeinfer import (
    attach_array_releases,
    attach_counted_array_returns,
    attach_documented_output_counts,
    attach_struct_input_arrays,
    infer_shapes,
)


def _fn(name, ret, params):
    return {
        "name": name,
        "returnType": {"c": ret, "canonical": ret},
        "params": [{"name": n, "cType": t, "canonical": t} for n, t in params],
    }


class ShapeInferTests(unittest.TestCase):
    def test_output_array_with_pointer_count(self):
        # temporal_time_split-style: non-const ** out-array + by-pointer count
        idl = {
            "functions": [
                _fn(
                    "temporal_time_split",
                    "Temporal **",
                    [
                        ("temp", "const Temporal *"),
                        ("duration", "const Interval *"),
                        ("torigin", "TimestampTz"),
                        ("time_bins", "TimestampTz **"),
                        ("count", "int *"),
                    ],
                )
            ]
        }
        idl, stats = infer_shapes(idl)
        sh = idl["functions"][0]["shape"]
        self.assertEqual(sh["outputArrays"], [{"param": "time_bins"}])
        self.assertEqual(sh["arrayReturn"]["lengthFrom"], {"kind": "param", "name": "count"})
        # element = return with one pointer level stripped (array of pointers)
        self.assertEqual(sh["arrayReturn"]["element"], {"c": "Temporal *", "canonical": "Temporal *"})
        self.assertEqual(stats["outputArrays"], 1)

    def test_scalar_array_return_element_is_by_value(self):
        # floatset_values-style: ``double *`` return + by-pointer count.  The
        # element strips one pointer level to the by-value scalar ``double`` so a
        # binding composes native-list-of-double with zero return-string parsing.
        idl = {"functions": [_fn("floatset_values", "double *", [("s", "const Set *"), ("count", "int *")])]}
        idl, stats = infer_shapes(idl)
        ar = idl["functions"][0]["shape"]["arrayReturn"]
        self.assertEqual(ar["lengthFrom"], {"kind": "param", "name": "count"})
        self.assertEqual(ar["element"], {"c": "double", "canonical": "double"})
        self.assertEqual(stats["arrayReturn"], 1)

    def test_two_parallel_output_arrays(self):
        idl = {
            "functions": [
                _fn(
                    "tfloat_value_time_split",
                    "Temporal **",
                    [
                        ("temp", "const Temporal *"),
                        ("vsize", "double"),
                        ("value_bins", "double **"),
                        ("time_bins", "TimestampTz **"),
                        ("count", "int *"),
                    ],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        self.assertEqual(
            idl["functions"][0]["shape"]["outputArrays"], [{"param": "value_bins"}, {"param": "time_bins"}]
        )

    def test_index_pair_return_records_its_group_size(self):
        # edwithin_tgeoarr_tgeoarr-style: the NxN kernels answer "which element of
        # one array relates to which of the other", so `count` is a number of index
        # PAIRS and the `int *` return holds 2 * count ints, [i0, j0, i1, j1, ...].
        # Without the group size a consumer reads `count` ints and gets half.
        idl = {
            "functions": [
                _fn(
                    "edwithin_tgeoarr_tgeoarr",
                    "int *",
                    [
                        ("arr1", "const Temporal **"),
                        ("count1", "int"),
                        ("arr2", "const Temporal **"),
                        ("count2", "int"),
                        ("dist", "double"),
                        ("count", "int *"),
                    ],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        ar = idl["functions"][0]["shape"]["arrayReturn"]
        self.assertEqual(ar["lengthFrom"], {"kind": "param", "name": "count"})
        self.assertEqual(ar["element"], {"c": "int", "canonical": "int"})
        self.assertEqual(ar["groupSize"], 2)

    def test_ordinary_array_return_records_no_group_size(self):
        # A scalar array return counts its own elements, so it carries no group
        # size and a binding reads `lengthFrom` elements unchanged.
        idl = {"functions": [_fn("floatset_values", "double *", [("s", "const Set *"), ("count", "int *")])]}
        idl, _ = infer_shapes(idl)
        self.assertNotIn("groupSize", idl["functions"][0]["shape"]["arrayReturn"])

    def test_index_pair_rule_needs_an_array_argument(self):
        # The factor comes from the NxN shape, not from returning `int *`: a
        # function with no (TYPE **, int) argument pair counts its own ints.
        idl = {"functions": [_fn("some_int_array_fn", "int *", [("temp", "const Temporal *"), ("count", "int *")])]}
        idl, _ = infer_shapes(idl)
        self.assertNotIn("groupSize", idl["functions"][0]["shape"]["arrayReturn"])

    def test_input_array_with_value_count_is_read_not_written(self):
        # tsequence_make-style: ** input array carries its length BY VALUE
        idl = {
            "functions": [
                _fn(
                    "tsequence_make",
                    "TSequence *",
                    [("instants", "const TInstant **"), ("count", "int"), ("lower_inc", "bool")],
                )
            ]
        }
        idl, stats = infer_shapes(idl)
        shape = idl["functions"][0]["shape"]
        self.assertEqual(stats["outputArrays"], 0)
        self.assertNotIn("outputArrays", shape)
        self.assertEqual(
            shape["inputArrays"],
            [
                {
                    "param": "instants",
                    "lengthFrom": {"kind": "param", "name": "count"},
                    "element": {"c": "TInstant *", "canonical": "TInstant *"},
                }
            ],
        )

    def test_nonconst_input_array_with_value_count_is_read_not_written(self):
        # tsequenceset_make_gaps-style: non-const ** but BY-VALUE count => input
        idl = {
            "functions": [
                _fn(
                    "tsequenceset_make_gaps",
                    "TSequenceSet *",
                    [("instants", "TInstant **"), ("count", "int"), ("maxt", "const Interval *")],
                )
            ]
        }
        idl, stats = infer_shapes(idl)
        self.assertEqual(stats["outputArrays"], 0)
        self.assertEqual(idl["functions"][0]["shape"]["inputArrays"][0]["param"], "instants")

    def test_a_length_is_read_by_position_not_by_its_name(self):
        # The names disagree across the surface — `ngeoms`, `keys_len`, `size`
        # — and each is the length of the array before it.
        idl = {
            "functions": [
                _fn(
                    "geo_cluster_kmeans",
                    "int *",
                    [("geoms", "const GSERIALIZED **"), ("ngeoms", "uint32_t"), ("k", "uint32_t"), ("count", "int *")],
                ),
                _fn(
                    "jsonb_delete_array",
                    "Jsonb *",
                    [("jb", "const Jsonb *"), ("keys_elems", "text **"), ("keys_len", "int")],
                ),
                _fn("set_from_wkb", "Set *", [("wkb", "const uint8_t *"), ("size", "size_t")]),
            ]
        }
        idl, stats = infer_shapes(idl)
        lengths = {f["name"]: f["shape"]["inputArrays"][0]["lengthFrom"]["name"] for f in idl["functions"]}
        self.assertEqual(
            lengths, {"geo_cluster_kmeans": "ngeoms", "jsonb_delete_array": "keys_len", "set_from_wkb": "size"}
        )
        self.assertEqual(stats["inputArrays"], 3)
        # The byte buffer's element is the scalar itself, not a pointer to one.
        self.assertEqual(idl["functions"][2]["shape"]["inputArrays"][0]["element"]["c"], "uint8_t")

    def test_a_value_beside_a_number_is_not_an_array(self):
        # `text_left(text *txt, int n)` takes ONE text and a character count;
        # a pointer to a MEOS value type beside an integer says nothing about
        # an array, and only a pointer to a C scalar does.
        idl = {
            "functions": [
                _fn("text_left", "text *", [("txt", "text *"), ("n", "int")]),
                _fn("jsonb_hash_extended", "uint64_t", [("jb", "const Jsonb *"), ("seed", "uint64_t")]),
                _fn("interval_in", "Interval *", [("str", "const char *"), ("typmod", "int32")]),
            ]
        }
        idl, stats = infer_shapes(idl)
        self.assertEqual(stats["inputArrays"], 0)
        for f in idl["functions"]:
            self.assertNotIn("inputArrays", f.get("shape", {}))

    def test_a_run_of_arrays_shares_the_length_that_follows_it(self):
        # `jsonb_make_two_arg(text **keys, text **values, int count)` pairs the
        # two arrays element by element and counts them once, so `count` is the
        # length of BOTH; reading only the array it sits beside drops the other.
        idl = {
            "functions": [
                _fn("jsonb_make_two_arg", "Jsonb *", [("keys", "text **"), ("values", "text **"), ("count", "int")]),
                _fn(
                    "tpointseq_make_coords",
                    "TSequence *",
                    [
                        ("xcoords", "const double *"),
                        ("ycoords", "const double *"),
                        ("zcoords", "const double *"),
                        ("times", "const TimestampTz *"),
                        ("count", "int"),
                        ("srid", "int32_t"),
                    ],
                ),
            ]
        }
        idl, stats = infer_shapes(idl)
        self.assertEqual(
            [(a["param"], a["lengthFrom"]["name"]) for a in idl["functions"][0]["shape"]["inputArrays"]],
            [("keys", "count"), ("values", "count")],
        )
        self.assertEqual(
            [(a["param"], a["lengthFrom"]["name"]) for a in idl["functions"][1]["shape"]["inputArrays"]],
            [("xcoords", "count"), ("ycoords", "count"), ("zcoords", "count"), ("times", "count")],
        )
        self.assertEqual(stats["inputArrays"], 6)

    def test_an_array_counted_on_its_own_keeps_its_own_length(self):
        # The counter-case the run rule must not swallow: a family that counts
        # each array separately declares each one beside ITS length, so every
        # run is one long and each array keeps the count it is declared with.
        idl = {
            "functions": [
                _fn(
                    "edwithin_tgeoarr_tgeoarr",
                    "int *",
                    [
                        ("arr1", "const Temporal **"),
                        ("count1", "int"),
                        ("arr2", "const Temporal **"),
                        ("count2", "int"),
                        ("dist", "double"),
                        ("count", "int *"),
                    ],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        self.assertEqual(
            [(a["param"], a["lengthFrom"]["name"]) for a in idl["functions"][0]["shape"]["inputArrays"]],
            [("arr1", "count1"), ("arr2", "count2")],
        )

    def test_an_out_array_is_not_read_as_an_input_one(self):
        # `temporal_time_split(temp, ..., TimestampTz **bins, int *count)` writes
        # `bins` back, and its length being BY POINTER is what says so.
        idl = {
            "functions": [
                _fn(
                    "temporal_time_split",
                    "Temporal **",
                    [("temp", "const Temporal *"), ("bins", "TimestampTz **"), ("count", "int *")],
                )
            ]
        }
        idl, stats = infer_shapes(idl)
        shape = idl["functions"][0]["shape"]
        self.assertEqual(stats["inputArrays"], 0)
        self.assertNotIn("inputArrays", shape)
        self.assertEqual(shape["outputArrays"], [{"param": "bins"}])

    def test_an_array_of_bare_meos_values_is_not_callee_allocated(self):
        # `jsonb_each(jb, Jsonb **values, int *count)` fills an array the CALLER
        # allocates: stripping the write-back and the array levels leaves `Jsonb`,
        # a value MEOS holds by reference, so `values` cannot be the address of an
        # array MEOS made.  Its callee-allocated sibling spells the same element
        # `SpanSet ***periods`.  A binding reading this one as callee-allocated
        # hands MEOS one element's worth of storage for `count` of them.
        idl = {
            "functions": [
                _fn("jsonb_each", "text **", [("jb", "const Jsonb *"), ("values", "Jsonb **"), ("count", "int *")]),
                _fn(
                    "tdwithin_tgeoarr_tgeoarr",
                    "int *",
                    [("arr1", "const Temporal **"), ("count1", "int"), ("periods", "SpanSet ***"), ("count", "int *")],
                ),
            ]
        }
        idl, stats = infer_shapes(idl)
        self.assertNotIn("outputArrays", idl["functions"][0]["shape"])
        self.assertEqual(idl["functions"][1]["shape"]["outputArrays"], [{"param": "periods"}])
        self.assertEqual(stats["outputArrays"], 1)


class StructInputArrayTests(unittest.TestCase):
    """#attach_struct_input_arrays reads a contiguous array of structs from the @param text."""

    def test_a_documented_array_of_structs_is_an_input_array(self):
        idl = {"functions": [_fn("spanset_make", "SpanSet *", [("spans", "Span *"), ("count", "int")])]}
        docs = {"spanset_make": {"spans": "Array of spans", "count": "Number of elements in the array"}}
        idl, n = attach_struct_input_arrays(idl, docs)
        self.assertEqual(n, 1)
        self.assertEqual(
            idl["functions"][0]["shape"]["inputArrays"],
            [
                {
                    "param": "spans",
                    "lengthFrom": {"kind": "param", "name": "count"},
                    "element": {"c": "Span", "canonical": "Span"},
                }
            ],
        )

    def test_one_struct_and_an_integer_is_no_array(self):
        idl = {"functions": [_fn("stbox_round", "STBox *", [("box", "const STBox *"), ("maxdd", "int")])]}
        docs = {"stbox_round": {"box": "Spatiotemporal box", "maxdd": "Maximum number of decimal digits"}}
        idl, n = attach_struct_input_arrays(idl, docs)
        self.assertEqual(n, 0)
        self.assertNotIn("shape", idl["functions"][0])

    def test_the_arrays_documented_before_an_array_of_structs_share_its_count(self):
        """As #test_a_documented_array_of_structs_is_an_input_array, with the run of
        arrays #_input_arrays ends at the array of structs before it."""
        idl = {
            "functions": [
                _fn(
                    "raster_value_series",
                    "Temporal *",
                    [
                        ("traj", "const Temporal *"),
                        ("rasts", "const struct Raster **"),
                        ("spans", "const Span *"),
                        ("count", "int"),
                        ("band", "int"),
                    ],
                )
            ]
        }
        docs = {
            "raster_value_series": {
                "traj": "Trajectory (temporal geometry point)",
                "rasts": "Array of the rasters of the series",
                "spans": "Array of the validity periods of the rasters, one per raster",
                "count": "Number of elements in the arrays",
            }
        }
        idl, n = attach_struct_input_arrays(idl, docs)
        self.assertEqual(n, 2)
        self.assertEqual(
            [
                (a["param"], a["lengthFrom"]["name"], a["element"]["canonical"])
                for a in idl["functions"][0]["shape"]["inputArrays"]
            ],
            [("rasts", "count", "struct Raster *"), ("spans", "count", "Span")],
        )

    def test_an_array_of_structs_shares_its_count_across_an_array_already_stated(self):
        """As #test_a_documented_array_of_structs_is_an_input_array, with the array of
        identifiers #_input_arrays states between the boxes and their count."""
        idl = {
            "functions": [
                _fn(
                    "rtree_load_span",
                    "bool",
                    [("rtree", "RTree *"), ("boxes", "const Span *"), ("ids", "const int64 *"), ("count", "int")],
                )
            ]
        }
        docs = {
            "rtree_load_span": {
                "rtree": "R-tree of spans",
                "boxes": "Array of @p count boxes",
                "ids": "Identifier of each box",
                "count": "Number of elements in the arrays",
            }
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_struct_input_arrays(idl, docs)
        self.assertEqual(n, 1)
        self.assertEqual(
            [(a["param"], a["lengthFrom"]["name"]) for a in idl["functions"][0]["shape"]["inputArrays"]],
            [("ids", "count"), ("boxes", "count")],
        )

    def test_a_pointer_before_an_array_of_structs_documented_otherwise_is_no_array(self):
        """As #test_one_struct_and_an_integer_is_no_array: the documentation, not the
        type alone, makes the pointer before the array of structs one of its run."""
        idl = {
            "functions": [
                _fn(
                    "f",
                    "Temporal *",
                    [("rasts", "const struct Raster **"), ("spans", "const Span *"), ("count", "int")],
                )
            ]
        }
        docs = {
            "f": {
                "rasts": "Rasters of the series",
                "spans": "Array of spans",
                "count": "Number of elements in the array",
            }
        }
        idl, n = attach_struct_input_arrays(idl, docs)
        self.assertEqual(n, 1)
        self.assertEqual([a["param"] for a in idl["functions"][0]["shape"]["inputArrays"]], ["spans"])

    def test_an_array_read_at_an_index_is_no_input_array(self):
        idl = {"functions": [_fn("meos_array_get", "void *", [("array", "MeosArray *"), ("n", "int")])]}
        docs = {"meos_array_get": {"array": "Array", "n": "Index"}}
        idl, n = attach_struct_input_arrays(idl, docs)
        self.assertEqual(n, 0)


class CountedArrayReturnTests(unittest.TestCase):
    """#attach_counted_array_returns states an array return as long as an input array."""

    def test_an_array_of_the_input_arrays_element_is_as_long_as_it(self):
        idl = {
            "functions": [
                _fn("temparr_round", "Temporal **", [("temp", "Temporal **"), ("count", "int"), ("maxdd", "int")])
            ]
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 1)
        self.assertEqual(
            idl["functions"][0]["shape"]["arrayReturn"],
            {
                "lengthFrom": {"kind": "param", "name": "count"},
                "element": {"c": "Temporal *", "canonical": "Temporal *"},
            },
        )

    def test_an_array_of_structs_is_as_long_as_the_array_of_structs_read(self):
        idl = {
            "functions": [
                _fn("stboxarr_round", "STBox *", [("boxarr", "const STBox *"), ("count", "int"), ("maxdd", "int")])
            ]
        }
        docs = {
            "stboxarr_round": {
                "boxarr": "Array of spatiotemporal boxes",
                "count": "Number of elements in the array",
                "maxdd": "Maximum number of decimal digits",
            }
        }
        idl, _ = infer_shapes(idl)
        idl, _ = attach_struct_input_arrays(idl, docs)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 1)
        self.assertEqual(
            idl["functions"][0]["shape"]["arrayReturn"],
            {"lengthFrom": {"kind": "param", "name": "count"}, "element": {"c": "STBox", "canonical": "STBox"}},
        )

    def test_an_array_of_strings_is_as_long_as_the_array_it_writes(self):
        # As #test_an_array_of_structs_is_as_long_as_the_array_of_structs_read, for the
        # text writer of an array, whose element differs from the array it reads.
        idl = {
            "functions": [
                _fn(
                    "tspatialarr_as_text",
                    "char **",
                    [("temparr", "const Temporal **"), ("count", "int"), ("maxdd", "int")],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 1)
        self.assertEqual(
            idl["functions"][0]["shape"]["arrayReturn"],
            {"lengthFrom": {"kind": "param", "name": "count"}, "element": {"c": "char *", "canonical": "char *"}},
        )

    def test_one_string_of_an_input_array_is_no_array(self):
        # Refuting case, as #test_one_element_of_the_input_arrays_type_is_no_array: a
        # `char *` return is one string written of the whole array.
        idl = {
            "functions": [
                _fn(
                    "tposechainarr_as_geopose",
                    "char *",
                    [("temparr", "const Temporal **"), ("count", "int"), ("precision", "int")],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 0)
        self.assertNotIn("arrayReturn", idl["functions"][0]["shape"])

    def test_strings_beside_two_input_arrays_name_no_length(self):
        # Refuting case, as #test_an_array_counted_on_its_own_keeps_its_own_length reads
        # two arrays: neither says how many strings come back.
        idl = {
            "functions": [
                _fn(
                    "pairs_as_text",
                    "char **",
                    [
                        ("arr1", "const Temporal **"),
                        ("count1", "int"),
                        ("arr2", "const Temporal **"),
                        ("count2", "int"),
                    ],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 0)
        self.assertNotIn("arrayReturn", idl["functions"][0]["shape"])

    def test_one_element_of_the_input_arrays_type_is_no_array(self):
        # Refuting case: the return is the element type itself, one value made of
        # the `count` read, so it states no array return.
        idl = {"functions": [_fn("temporal_merge_array", "Temporal *", [("temparr", "Temporal **"), ("count", "int")])]}
        idl, _ = infer_shapes(idl)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 0)
        self.assertNotIn("arrayReturn", idl["functions"][0]["shape"])

    def test_one_struct_and_an_integer_is_no_array(self):
        # Refuting case: without an input array there is no length to take.
        idl = {"functions": [_fn("stbox_round", "STBox *", [("box", "const STBox *"), ("maxdd", "int")])]}
        docs = {"stbox_round": {"box": "Spatiotemporal box", "maxdd": "Maximum number of decimal digits"}}
        idl, _ = infer_shapes(idl)
        idl, _ = attach_struct_input_arrays(idl, docs)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 0)
        self.assertNotIn("arrayReturn", idl["functions"][0].get("shape") or {})

    def test_an_output_count_keeps_its_length(self):
        # geo_cluster_intersecting reads `ngeoms` geometries and returns `*count`
        # clusters: the output count, not the input length, is the length.
        idl = {
            "functions": [
                _fn(
                    "geo_cluster_intersecting",
                    "GSERIALIZED **",
                    [("geoms", "const GSERIALIZED **"), ("ngeoms", "int"), ("count", "int *")],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_counted_array_returns(idl)
        self.assertEqual(n, 0)
        self.assertEqual(idl["functions"][0]["shape"]["arrayReturn"]["lengthFrom"], {"kind": "param", "name": "count"})

    def test_an_output_array_beside_no_array_return_states_its_length(self):
        # tpoint_as_mvtgeom answers a bool, one geometry through gsarr and
        # `*count` timestamps through timesarr: with no array return to take a
        # length from, the out-array states the count itself (#_shape_from_count).
        idl = {
            "functions": [
                _fn(
                    "tpoint_as_mvtgeom",
                    "bool",
                    [
                        ("temp", "const Temporal *"),
                        ("gsarr", "GSERIALIZED **"),
                        ("timesarr", "int64 **"),
                        ("count", "int *"),
                    ],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        shape = idl["functions"][0]["shape"]
        self.assertNotIn("arrayReturn", shape)
        self.assertEqual(
            shape["outputArrays"], [{"param": "timesarr", "lengthFrom": {"kind": "param", "name": "count"}}]
        )

    def test_a_value_of_no_fixed_length_returned_beside_a_count_is_one_value(self):
        # Same harness as #test_an_output_array_beside_no_array_return_states_its_length,
        # in tpoint_as_mvtgeom's present form: it answers one geometry and
        # `*count` timestamps through timesarr; geo_mem_size sizes a
        # GSERIALIZED, so a GSERIALIZED * is one value and the count is the
        # out-array's alone.
        mvt = _fn(
            "tpoint_as_mvtgeom",
            "GSERIALIZED *",
            [("temp", "const Temporal *"), ("bounds", "const STBox *"), ("timesarr", "int64_t **"), ("count", "int *")],
        )
        size = _fn("geo_mem_size", "size_t", [("gs", "const GSERIALIZED *")])
        idl, stats = infer_shapes({"functions": [mvt, size]})
        shape = idl["functions"][0]["shape"]
        self.assertNotIn("arrayReturn", shape)
        self.assertEqual(stats["arrayReturn"], 0)
        self.assertEqual(
            shape["outputArrays"], [{"param": "timesarr", "lengthFrom": {"kind": "param", "name": "count"}}]
        )
        # The sizing function is what decides: without it the same signature
        # reads as an array of `*count` geometries.
        idl, _ = infer_shapes(
            {"functions": [_fn(mvt["name"], "GSERIALIZED *", [(p["name"], p["cType"]) for p in mvt["params"]])]}
        )
        self.assertIn("arrayReturn", idl["functions"][0]["shape"])

    def test_a_value_of_fixed_length_returned_beside_a_count_is_an_array(self):
        # Same harness as #test_output_array_with_pointer_count: set_spans
        # answers `*count` spans, and a Span has no `_mem_size`, so its pointer
        # return stays an array even beside a sized type.
        idl = {
            "functions": [
                _fn("set_spans", "Span *", [("s", "const Set *"), ("count", "int *")]),
                _fn("set_mem_size", "int", [("s", "const Set *")]),
            ]
        }
        idl, _ = infer_shapes(idl)
        self.assertEqual(idl["functions"][0]["shape"]["arrayReturn"]["lengthFrom"], {"kind": "param", "name": "count"})

    def test_an_output_array_beside_an_array_return_shares_its_length(self):
        # Same harness as #test_two_parallel_output_arrays: the array return
        # states the length, and the out-arrays beside it take it from there.
        idl = {
            "functions": [
                _fn(
                    "tfloat_value_split",
                    "Temporal **",
                    [("temp", "const Temporal *"), ("bins", "double **"), ("count", "int *")],
                )
            ]
        }
        idl, _ = infer_shapes(idl)
        self.assertEqual(idl["functions"][0]["shape"]["outputArrays"], [{"param": "bins"}])

    def test_a_documented_output_count_is_the_length_of_the_array_return(self):
        # jsonbset_exists_array answers `*rescount` booleans; its count is named
        # otherwise than `count`, and documented as the output array's number of
        # values (#attach_documented_output_counts).
        idl = {
            "functions": [
                _fn(
                    "jsonbset_exists_array",
                    "bool *",
                    [
                        ("set", "const Set *"),
                        ("keys", "text **"),
                        ("count", "int"),
                        ("any", "bool"),
                        ("rescount", "int *"),
                    ],
                )
            ]
        }
        docs = {
            "jsonbset_exists_array": {
                "count": "Number of elements in the input array",
                "rescount": "Number of values in the output array",
            }
        }
        idl, _ = infer_shapes(idl)
        idl, n = attach_documented_output_counts(idl, docs)
        self.assertEqual(n, 1)
        self.assertEqual(
            idl["functions"][0]["shape"]["arrayReturn"],
            {"lengthFrom": {"kind": "param", "name": "rescount"}, "element": {"c": "bool", "canonical": "bool"}},
        )

    def test_an_integer_out_parameter_documented_otherwise_is_no_count(self):
        # Same harness as #test_a_documented_output_count_is_the_length_of_the_array_return.
        idl = {"functions": [_fn("tbox_xmin_n", "int *", [("box", "const TBox *"), ("result", "int *")])]}
        docs = {"tbox_xmin_n": {"result": "Minimum X value"}}
        idl, n = attach_documented_output_counts(idl, docs)
        self.assertEqual(n, 0)
        self.assertNotIn("shape", idl["functions"][0])

    def _releasing(self, producer_element="GeomVal *", doc="Array answered by #raster_dump_as_polygons()"):
        """raster_dump_as_polygons and geomval_arr_free, shaped as the catalog
        shapes them, with `doc` on the released array."""
        idl = {
            "functions": [
                _fn(
                    "raster_dump_as_polygons",
                    producer_element,
                    [("rast", "const Raster *"), ("band", "int"), ("count", "int *")],
                ),
                _fn("geomval_arr_free", "void", [("gvarr", "GeomVal *"), ("count", "int")]),
            ]
        }
        docs = {"geomval_arr_free": {"gvarr": doc, "count": "Number of elements it holds"}}
        idl, _ = infer_shapes(idl)
        idl, _ = attach_struct_input_arrays(idl, docs)
        return idl, docs

    def test_an_array_return_states_the_function_documented_to_release_it(self):
        # geomval_arr_free documents its array as the one raster_dump_as_polygons
        # answers, and reads GeomVal values as that array holds them
        # (#attach_array_releases).
        idl, docs = self._releasing()
        idl, n = attach_array_releases(idl, docs)
        self.assertEqual(n, 1)
        self.assertEqual(
            idl["functions"][0]["shape"]["arrayReturn"]["releasedBy"],
            {"function": "geomval_arr_free", "param": "gvarr"},
        )

    def test_a_release_of_another_element_is_no_release(self):
        # Same harness as #test_an_array_return_states_the_function_documented_to_release_it:
        # an array of other values than the release reads is not the one it releases.
        idl, docs = self._releasing(producer_element="Pixel *")
        idl, n = attach_array_releases(idl, docs)
        self.assertEqual(n, 0)
        self.assertNotIn("releasedBy", idl["functions"][0]["shape"]["arrayReturn"])

    def test_an_array_documented_otherwise_names_no_release(self):
        # Same harness; "Array of polygons" names no function it was answered by.
        idl, docs = self._releasing(doc="Array of polygons")
        idl, n = attach_array_releases(idl, docs)
        self.assertEqual(n, 0)
        self.assertNotIn("releasedBy", idl["functions"][0]["shape"]["arrayReturn"])


if __name__ == "__main__":
    unittest.main()
