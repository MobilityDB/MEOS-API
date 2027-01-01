"""The columns of the row a SQL function returns, each fed by a named C value.

PostgreSQL declares the columns of a record-returning function as its OUT
arguments, and those of a function returning a composite type as the members
of that type. An OUT argument is no input: it leaves `args`, `argDefaults` and
`required` and becomes a column. Each column then names the C value feeding it,
matched by type, so the SQL column order and the C parameter order need not
agree: `from` is `return` (the value or array the function returns) or an
out-parameter, with `element` or `field` inside it. A column the wrapper
computes rather than reads is stated in `meta/sql-columns.json`: `ordinal`
numbers the rows from 1, `offset` is a constant the wrapper adds. A row with a
column nothing feeds, or fed from two C values alike, stops the catalog.

The catalog signature is built as #_attach of tests/test_sqlfn_setof.py builds
it, and the declarations are validated as #SchemaTests of tests/test_covering.py
validates its descriptor. Plain unittest, no pytest dependency; synthetic
sources via a temp dir.
"""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from parser.sqlfn import (
    _wrapper_sql_sigs,
    attach_array_shapes,
    attach_input_shapes,
    attach_row_sources,
    attach_sqlfn_map,
    declared_arrays,
    declared_columns,
    declared_composites,
    declared_inputs,
)

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = ROOT / "meta" / "sql-columns.json"
SCHEMA = ROOT / "meta" / "sql-columns.schema.json"

MEOS_C = """
/**
 * @ingroup meos_geo_rel_ever
 * @brief Return the pairs of indices of temporal geometries that are ever disjoint
 * @csqlfn #Edisjoint_tgeoarr_tgeoarr()
 */
int *
edisjoint_tgeoarr_tgeoarr(const Temporal **arr1, int count1,
  const Temporal **arr2, int count2, int *count)
{
}
"""

MDB_C = """
/**
 * @brief Return the pairs of indices of temporal geometries that are ever disjoint
 * @sqlfn eDisjointPairs()
 */
Datum
Edisjoint_tgeoarr_tgeoarr(PG_FUNCTION_ARGS)
{
}
"""

MDB_SQL = """
CREATE TYPE index_tbox AS (
  index integer,
  tile tbox
);
CREATE FUNCTION eDisjointPairs(tgeometry[], tgeometry[], OUT i integer, OUT j integer)
  RETURNS SETOF record
  AS 'MODULE_PATHNAME', 'Edisjoint_tgeoarr_tgeoarr'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION tDisjointPairs(tgeometry[], tgeometry[], OUT i integer, OUT j integer,
    OUT periods tstzspanset)
  RETURNS SETOF record
  AS 'MODULE_PATHNAME', 'Tdisjoint_tgeoarr_tgeoarr'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION timeTiles(tbox, interval, timestamptz DEFAULT '2000-01-03')
  RETURNS SETOF index_tbox
  AS 'MODULE_PATHNAME', 'Tbox_time_tiles'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION unnest(intset)
  RETURNS SETOF integer
  AS 'MODULE_PATHNAME', 'Set_unnest'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION pixelAsPoints(rast raster, band integer DEFAULT 1,
    exclude_nodata_value boolean DEFAULT true)
  RETURNS TABLE(geom geometry, val double precision, x integer, y integer)
  AS 'MODULE_PATHNAME', 'Raster_pixel_as_points'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION bandNumbers(raster)
  RETURNS TABLE (nband integer)
  AS 'MODULE_PATHNAME', 'Raster_band_numbers'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION dumpAsPolygons(rast raster, band integer DEFAULT 1,
    exclude_nodata_value boolean DEFAULT true)
  RETURNS SETOF geomval
  AS 'MODULE_PATHNAME', 'Raster_dump_as_polygons'
  LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
"""


def _sigs():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "x.sql").write_text(MDB_SQL)
        return _wrapper_sql_sigs(d)


class ColumnDeclarationTests(unittest.TestCase):
    def test_out_arguments_are_columns_not_args(self):
        s = _sigs()["Edisjoint_tgeoarr_tgeoarr"][0]
        self.assertEqual(s["args"], ["tgeometry[]", "tgeometry[]"])
        self.assertEqual(s["required"], 2)
        self.assertEqual(s["argDefaults"], [None, None])
        self.assertEqual(s["columns"], [("i", "integer"), ("j", "integer")])

    def test_every_out_argument_is_a_column(self):
        s = _sigs()["Tdisjoint_tgeoarr_tgeoarr"][0]
        self.assertEqual(s["args"], ["tgeometry[]", "tgeometry[]"])
        self.assertEqual(s["columns"], [("i", "integer"), ("j", "integer"), ("periods", "tstzspanset")])

    def test_a_composite_return_type_gives_its_members(self):
        s = _sigs()["Tbox_time_tiles"][0]
        self.assertEqual(s["ret"], "index_tbox")
        self.assertEqual(s["columns"], [("index", "integer"), ("tile", "tbox")])
        self.assertEqual(s["argDefaults"], [None, None, "'2000-01-03'"])

    def test_a_composite_of_another_extension_gives_its_declared_members(self):
        """As #test_a_composite_return_type_gives_its_members, for a type the SQL does
        not create: geomval's members are those meta/sql-columns.json states for it."""
        s = _sigs()["Raster_dump_as_polygons"][0]
        self.assertEqual((s["ret"], s["retSet"]), ("geomval", True))
        self.assertEqual(s["columns"], [("geom", "geometry"), ("val", "double precision")])

    def test_returns_table_is_a_set_of_records_of_its_columns(self):
        """As #test_out_arguments_are_columns_not_args: RETURNS TABLE is PostgreSQL's
        set of rows whose columns are OUT arguments."""
        s = _sigs()["Raster_pixel_as_points"][0]
        self.assertEqual((s["ret"], s["retSet"]), ("record", True))
        self.assertEqual(s["args"], ["raster", "integer", "boolean"])
        self.assertEqual(
            s["columns"], [("geom", "geometry"), ("val", "double precision"), ("x", "integer"), ("y", "integer")]
        )

    def test_returns_table_of_one_column_is_a_set_of_its_type(self):
        """As #test_one_value_has_no_columns, for the one column of a RETURNS TABLE."""
        s = _sigs()["Raster_band_numbers"][0]
        self.assertEqual((s["ret"], s["retSet"], s["columns"]), ("integer", True, None))

    def test_one_value_has_no_columns(self):
        self.assertIsNone(_sigs()["Set_unnest"][0]["columns"])

    def test_the_catalog_signature_lists_its_columns(self):
        idl = {"functions": [{"name": "edisjoint_tgeoarr_tgeoarr", "api": "public"}]}
        with tempfile.TemporaryDirectory() as d:
            meos, mdb, sql = (Path(d) / "meos" / "src", Path(d) / "mdb", Path(d) / "sql")
            for p in (meos / "temporal", mdb, sql):
                p.mkdir(parents=True)
            (meos / "temporal" / "meos_catalog.c").write_text("")
            (meos / "x.c").write_text(MEOS_C)
            (mdb / "y.c").write_text(MDB_C)
            (sql / "z.sql").write_text(MDB_SQL)
            idl, _, _ = attach_sqlfn_map(idl, str(meos), str(mdb), str(sql))
        sig = idl["functions"][0]["sqlSignatures"][0]
        self.assertEqual(sig["args"], ["tgeometry[]", "tgeometry[]"])
        self.assertEqual(sig["columns"], [{"name": "i", "type": "integer"}, {"name": "j", "type": "integer"}])
        self.assertNotIn("argDefaults", sig)


# The catalog facts the matching reads: the C type of each class, the temporal
# types, and the structs a returned array can hold.
CATALOG = {
    "objectModel": {
        "classes": {
            "TBox": {"cType": "TBox"},
            "TsTzSpanSet": {"cType": "SpanSet"},
        }
    },
    "temporalTypes": {"tbigint": {}, "tgeometry": {}},
    "structs": [
        {"name": "Match", "fields": [{"name": "i", "cType": "int"}, {"name": "j", "cType": "int"}]},
        {"name": "TBox", "fields": [{"name": "period", "cType": "Span"}, {"name": "span", "cType": "Span"}]},
        {
            "name": "ValueCount",
            "fields": [
                {"name": "value", "cType": "double"},
                {"name": "count", "cType": "uint32_t"},
                {"name": "percent", "cType": "double"},
            ],
        },
    ],
}


def _cols(*pairs):
    return [{"name": n, "type": t} for n, t in pairs]


def _count():
    return {"name": "count", "cType": "int *"}


def _attach(func, declared=None):
    idl = copy.deepcopy(CATALOG)
    idl["functions"] = [func]
    idl, n = attach_row_sources(idl, declared or {})
    return idl["functions"][0]["sqlSignatures"][0]["columns"], n


VALUE_TIME_SPLIT = {
    "name": "tbigint_value_time_split",
    "sqlfn": "valueTimeSplit",
    "params": [
        {"name": "temp", "cType": "const Temporal *"},
        {"name": "vsize", "cType": "int64_t"},
        {"name": "value_bins", "cType": "int64_t **"},
        {"name": "time_bins", "cType": "TimestampTz **"},
        _count(),
    ],
    "returnType": {"c": "Temporal **"},
    "shape": {
        "arrayReturn": {"element": {"c": "Temporal *"}},
        "outputArrays": [{"param": "value_bins"}, {"param": "time_bins"}],
        "outParams": ["value_bins", "time_bins", "count"],
    },
    "sqlSignatures": [
        {
            "args": ["tbigint", "bigint"],
            "ret": "number_time_tbigint",
            "retSet": True,
            "columns": _cols(("number", "bigint"), ("time", "timestamptz"), ("tnumber", "tbigint")),
        }
    ],
}

# A row whose two columns are fed by two C values of one type, the returned keys
# and the out-parameter values, shaped as #VALUE_TIME_SPLIT is.
EACH_TEXT = {
    "name": "jsonb_each_text",
    "sqlfn": "jsonbEachText",
    "params": [{"name": "jb", "cType": "const Jsonb *"}, {"name": "values", "cType": "text **"}, _count()],
    "returnType": {"c": "text **"},
    "shape": {"arrayReturn": {"element": {"c": "text *"}}, "outParams": ["values", "count"]},
    "sqlSignatures": [
        {"args": ["jsonb"], "ret": "record", "retSet": True, "columns": _cols(("key", "text"), ("value", "text"))}
    ],
}


def _pairs(with_periods):
    params = [
        {"name": "arr1", "cType": "const Temporal **"},
        {"name": "count1", "cType": "int"},
        {"name": "arr2", "cType": "const Temporal **"},
        {"name": "count2", "cType": "int"},
        _count(),
    ]
    shape = {"arrayReturn": {"element": {"c": "int"}, "groupSize": 2}, "outParams": ["count"]}
    cols = [("i", "integer"), ("j", "integer")]
    if with_periods:
        params.append({"name": "periods", "cType": "SpanSet ***"})
        shape["outParams"].append("periods")
        shape["outputArrays"] = [{"param": "periods"}]
        cols.append(("periods", "tstzspanset"))
    return {
        "name": "tdisjoint_tgeoarr_tgeoarr" if with_periods else "edisjoint_tgeoarr_tgeoarr",
        "sqlfn": "tDisjointPairs" if with_periods else "eDisjointPairs",
        "params": params,
        "returnType": {"c": "int *"},
        "shape": shape,
        "sqlSignatures": [
            {"args": ["tgeometry[]", "tgeometry[]"], "ret": "record", "retSet": True, "columns": _cols(*cols)}
        ],
    }


PAIRS_OFFSET = {"i": {"offset": 1}, "j": {"offset": 1}}


def _value_count(sqlfn, column):
    """A row of `sqlfn` reading the value of a `ValueCount` and one more field, built
    as #_pairs builds the rows of a pair."""
    return {
        "name": "raster_value_count",
        "sqlfn": sqlfn,
        "params": [{"name": "rast", "cType": "const Raster *"}, _count()],
        "returnType": {"c": "ValueCount *"},
        "shape": {"arrayReturn": {"element": {"c": "ValueCount"}}, "outParams": ["count"]},
        "sqlSignatures": [
            {"args": ["raster"], "ret": "record", "retSet": True, "columns": _cols(("value", "float"), column)}
        ],
    }


class RowSourceTests(unittest.TestCase):
    def test_columns_match_their_source_by_type_not_by_position(self):
        """The SQL row is (number, time, tnumber); C returns the fragments and
        writes the bins to its out-parameters."""
        cols, n = _attach(copy.deepcopy(VALUE_TIME_SPLIT))
        self.assertEqual(n, 1)
        self.assertEqual(
            [(c["name"], c["from"]) for c in cols],
            [("number", "value_bins"), ("time", "time_bins"), ("tnumber", "return")],
        )

    def test_a_flattened_pair_feeds_one_column_per_element(self):
        cols, _ = _attach(_pairs(False), {"eDisjointPairs": PAIRS_OFFSET})
        self.assertEqual(
            cols,
            [
                {"name": "i", "type": "integer", "from": "return", "element": 0, "offset": 1},
                {"name": "j", "type": "integer", "from": "return", "element": 1, "offset": 1},
            ],
        )

    def test_an_out_parameter_array_feeds_the_column_after_the_pair(self):
        cols, _ = _attach(_pairs(True), {"tDisjointPairs": PAIRS_OFFSET})
        self.assertEqual(cols[2], {"name": "periods", "type": "tstzspanset", "from": "periods"})
        self.assertEqual([c.get("element") for c in cols[:2]], [0, 1])

    def test_a_struct_element_feeds_one_column_per_field(self):
        func = {
            "name": "temporal_dyn_time_warp_path",
            "sqlfn": "dynTimeWarpPath",
            "params": [{"name": "temp1", "cType": "const Temporal *"}, _count()],
            "returnType": {"c": "Match *"},
            "shape": {"arrayReturn": {"element": {"c": "Match"}}, "outParams": ["count"]},
            "sqlSignatures": [
                {
                    "args": ["tgeometry"],
                    "ret": "warp",
                    "retSet": True,
                    "columns": _cols(("i", "integer"), ("j", "integer")),
                }
            ],
        }
        cols, _ = _attach(func)
        self.assertEqual([(c["from"], c["field"]) for c in cols], [("return", "i"), ("return", "j")])

    def test_a_fixed_array_feeds_one_column_per_element(self):
        func = {
            "name": "pose_quaternion",
            "sqlfn": "quaternion",
            "params": [{"name": "pose", "cType": "const Pose *"}, _count()],
            "returnType": {"c": "double *"},
            "shape": {"arrayReturn": {"element": {"c": "double"}}, "outParams": ["count"]},
            "sqlSignatures": [
                {
                    "args": ["pose"],
                    "ret": "quaternion",
                    "columns": _cols(("W", "float"), ("X", "float"), ("Y", "float"), ("Z", "float")),
                }
            ],
        }
        cols, _ = _attach(func)
        self.assertEqual([(c["from"], c["element"]) for c in cols], [("return", k) for k in range(4)])

    def test_an_ordinal_column_is_declared_and_a_class_is_one_value(self):
        """A `TBox` tile is one value of the class, not its fields."""
        func = {
            "name": "tintbox_time_tiles",
            "sqlfn": "timeTiles",
            "params": [{"name": "box", "cType": "const TBox *"}, _count()],
            "returnType": {"c": "TBox *"},
            "shape": {"arrayReturn": {"element": {"c": "TBox"}}, "outParams": ["count"]},
            "sqlSignatures": [
                {
                    "args": ["tbox"],
                    "ret": "index_tbox",
                    "retSet": True,
                    "columns": _cols(("index", "integer"), ("tile", "tbox")),
                }
            ],
        }
        cols, _ = _attach(func, {"index_tbox": {"index": {"from": "ordinal"}}})
        self.assertEqual(
            cols,
            [
                {"name": "index", "type": "integer", "from": "ordinal"},
                {"name": "tile", "type": "tbox", "from": "return"},
            ],
        )

    def test_a_found_flag_feeds_no_column(self):
        """A `bool` returned beside out-parameters says whether there is a row."""
        func = {
            "name": "tpoint_as_mvtgeom",
            "sqlfn": "asMVTGeom",
            "params": [
                {"name": "temp", "cType": "const Temporal *"},
                {"name": "gsarr", "cType": "GSERIALIZED **"},
                {"name": "timesarr", "cType": "int64_t **"},
                _count(),
            ],
            "returnType": {"c": "bool"},
            "shape": {"outputArrays": [{"param": "timesarr"}], "outParams": ["gsarr", "timesarr", "count"]},
            "sqlSignatures": [
                {
                    "args": ["tgeometry"],
                    "ret": "geom_times",
                    "columns": _cols(("geom", "geometry"), ("times", "bigint[]")),
                }
            ],
        }
        cols, _ = _attach(func)
        self.assertEqual([(c["name"], c["from"]) for c in cols], [("geom", "gsarr"), ("times", "timesarr")])

    def test_a_row_without_columns_is_left_alone(self):
        func = copy.deepcopy(VALUE_TIME_SPLIT)
        del func["sqlSignatures"][0]["columns"]
        idl = copy.deepcopy(CATALOG)
        idl["functions"] = [func]
        _, n = attach_row_sources(idl, {})
        self.assertEqual(n, 0)


def _dump_values(args):
    """raster_dump_values over the SQL signature `args` returning the rows (nband,
    valarray) a wrapper loop over bands answers, and its one-band signature."""
    return {
        "name": "raster_dump_values",
        "sqlfn": "dumpValues",
        "params": [
            {"name": "rast", "cType": "const Raster *"},
            {"name": "band", "cType": "int"},
            {"name": "exclude_nodata", "cType": "bool"},
            {"name": "nodata", "cType": "bool **"},
            _count(),
        ],
        "returnType": {"c": "double *"},
        "shape": {
            "arrayReturn": {"lengthFrom": {"kind": "param", "name": "count"}, "element": {"c": "double"}},
            "outputArrays": [{"param": "nodata"}],
            "outParams": ["nodata", "count"],
        },
        "sqlSignatures": [
            {
                "args": args,
                "ret": "record",
                "retSet": True,
                "columns": _cols(("nband", "integer"), ("valarray", "double precision[]")),
            },
            {"args": ["raster", "integer", "boolean"], "ret": "double precision[]"},
        ],
    }


DUMP_VALUES_LAYOUT = {"dumpValues": {"nulls": "nodata", "rowLength": {"call": "raster_width", "args": ["rast"]}}}
DUMP_VALUES_LOOP = {"dumpValues": {"call": "raster_num_bands", "args": ["rast"]}}


def _attach_raster(func, layouts=None, loops=None):
    """The catalog of `func` and of raster_num_bands through #attach_row_sources."""
    idl = copy.deepcopy(CATALOG)
    idl["objectModel"]["classes"]["Raster"] = {"cType": "Raster"}
    idl["functions"] = [func, {"name": "raster_num_bands", "api": "public"}]
    idl, _ = attach_row_sources(
        idl,
        {},
        DUMP_VALUES_LAYOUT if layouts is None else layouts,
        DUMP_VALUES_LOOP if loops is None else loops,
    )
    return idl


def _dump_every_band():
    """raster_dump_values, its array of bands NULL by default as MobilityDB declares it."""
    func = _dump_values(["raster", "integer[]", "boolean"])
    func["sqlSignatures"][0]["argDefaults"] = [None, "NULL", "true"]
    return func


class UnfedRowTests(unittest.TestCase):
    def test_a_loop_over_an_array_is_a_composition(self):
        """As #test_the_coordinates_are_gathered_into_the_values of tests/test_compositions.py:
        dumpValues(raster, integer[], boolean) calls raster_dump_values once per band of its
        array, each row the band and its values, and the signature of one band keeps its place."""
        idl = _attach_raster(_dump_every_band())
        self.assertEqual([s["args"] for s in idl["functions"][0]["sqlSignatures"]], [["raster", "integer", "boolean"]])
        self.assertEqual(
            idl["compositions"],
            [
                {
                    "sqlName": "dumpValues",
                    "args": ["raster", "integer[]", "boolean"],
                    "required": 1,
                    "argDefaults": [None, "NULL", "true"],
                    "ret": "record",
                    "retSet": True,
                    "columns": [
                        {"name": "nband", "type": "integer", "from": "each"},
                        {
                            "name": "valarray",
                            "type": "double precision[]",
                            "from": "return",
                            "arrayShape": DUMP_VALUES_LAYOUT["dumpValues"],
                        },
                    ],
                    "operands": [
                        {"arg": 0, "param": "rast"},
                        {"each": 1, "param": "band", "absent": DUMP_VALUES_LOOP["dumpValues"]},
                        {"arg": 2, "param": "exclude_nodata"},
                    ],
                    "call": "raster_dump_values",
                }
            ],
        )

    def test_a_loop_over_an_array_a_call_may_omit_states_its_elements(self):
        """A NULL array read by no statement, or by one naming a function the catalog does not
        hold, leaves a binding without the elements to loop over."""
        for loops in ({}, {"dumpValues": {"call": "raster_bands", "args": ["rast"]}}):
            with self.assertRaisesRegex(ValueError, "dumpValues"):
                _attach_raster(_dump_every_band(), loops=loops)

    def test_a_loop_whose_null_elements_no_layout_names_stops_the_catalog(self):
        with self.assertRaisesRegex(ValueError, "dumpValues"):
            _attach_raster(_dump_every_band(), layouts={})

    def test_an_unfed_row_of_a_fitting_signature_still_stops_the_catalog(self):
        """As #test_a_column_no_c_value_fits_stops_the_catalog, for a signature that fits."""
        with self.assertRaisesRegex(ValueError, "dumpValues"):
            _attach_raster(_dump_values(["raster", "integer", "boolean"]))

    def test_a_column_no_c_value_fits_stops_the_catalog(self):
        func = copy.deepcopy(VALUE_TIME_SPLIT)
        func["sqlSignatures"][0]["columns"][0]["type"] = "text"
        with self.assertRaisesRegex(ValueError, "valueTimeSplit.*number_time_tbigint"):
            _attach(func)

    def test_a_column_two_c_values_fit_stops_the_catalog(self):
        func = copy.deepcopy(VALUE_TIME_SPLIT)
        func["params"][3] = {"name": "time_bins", "cType": "int64_t **"}
        func["sqlSignatures"][0]["columns"][1]["type"] = "bigint"
        with self.assertRaises(ValueError):
            _attach(func)

    def test_a_c_value_feeding_no_column_stops_the_catalog(self):
        func = copy.deepcopy(VALUE_TIME_SPLIT)
        del func["sqlSignatures"][0]["columns"][1]
        with self.assertRaises(ValueError):
            _attach(func)

    def test_an_undeclared_offset_is_not_invented(self):
        """Without its declaration the pair reads the C indices as they are."""
        cols, _ = _attach(_pairs(False))
        self.assertNotIn("offset", cols[0])

    def test_two_c_values_of_one_type_need_a_statement(self):
        """As #test_a_column_two_c_values_fit_stops_the_catalog, over EACH_TEXT."""
        with self.assertRaises(ValueError):
            _attach(copy.deepcopy(EACH_TEXT))

    def test_a_stated_source_naming_no_c_value_stops_the_catalog(self):
        """As #test_a_column_no_c_value_fits_stops_the_catalog, for a statement."""
        with self.assertRaises(ValueError):
            _attach(copy.deepcopy(EACH_TEXT), {"jsonbEachText": {"key": {"from": "return"}, "value": {"from": "vals"}}})

    def test_a_stated_source_feeds_its_column(self):
        """As #test_an_ordinal_column_is_declared_and_a_class_is_one_value states
        an ordinal, a statement names the C value of each column of EACH_TEXT."""
        cols, _ = _attach(
            copy.deepcopy(EACH_TEXT), {"jsonbEachText": {"key": {"from": "return"}, "value": {"from": "values"}}}
        )
        self.assertEqual(
            cols,
            [{"name": "key", "type": "text", "from": "return"}, {"name": "value", "type": "text", "from": "values"}],
        )

    def test_a_struct_field_no_column_reads_stops_the_catalog(self):
        """As #test_a_c_value_feeding_no_column_stops_the_catalog, for a field."""
        with self.assertRaises(ValueError):
            _attach(_value_count("valueCount", ("count", "integer")))

    def test_a_row_naming_fields_reads_those_only(self):
        """The rows of valueCount and valuePercent read two of the three fields of
        a `ValueCount`, the second field the one each names."""
        for sqlfn, column in (("valueCount", ("count", "integer")), ("valuePercent", ("percent", "float"))):
            name = column[0]
            cols, _ = _attach(
                _value_count(sqlfn, column), {sqlfn: {"value": {"field": "value"}, name: {"field": name}}}
            )
            self.assertEqual(
                [(c["name"], c["from"], c["field"]) for c in cols],
                [("value", "return", "value"), (name, "return", name)],
            )

    def test_a_stated_field_naming_no_field_stops_the_catalog(self):
        with self.assertRaises(ValueError):
            _attach(
                _value_count("valueCount", ("count", "integer")),
                {"valueCount": {"value": {"field": "value"}, "count": {"field": "total"}}},
            )


class DeclaredColumnsTests(unittest.TestCase):
    def test_the_declarations_validate(self):
        import jsonschema

        jsonschema.validate(json.loads(COLUMNS.read_text()), json.loads(SCHEMA.read_text()))

    def test_an_unknown_source_is_refused(self):
        import jsonschema

        doc = json.loads(COLUMNS.read_text())
        doc["rows"]["index_tbox"]["columns"]["index"] = {"from": "with ordinality"}
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(doc, json.loads(SCHEMA.read_text()))

    def test_the_declarations_are_read_by_row(self):
        declared = declared_columns(COLUMNS)
        self.assertEqual(declared["index_tbox"], {"index": {"from": "ordinal"}})
        self.assertEqual(declared["tDisjointPairs"], PAIRS_OFFSET)

    def test_the_composites_are_read_by_type(self):
        """As #test_the_declarations_are_read_by_row reads the rows."""
        self.assertEqual(declared_composites(COLUMNS)["geomval"], [("geom", "geometry"), ("val", "double precision")])

    def test_a_composite_member_without_a_type_is_refused(self):
        """As #test_an_unknown_source_is_refused refuses a row's column."""
        import jsonschema

        doc = json.loads(COLUMNS.read_text())
        doc["composites"]["geomval"]["columns"][0] = ["geom"]
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(doc, json.loads(SCHEMA.read_text()))

    def test_the_array_layouts_are_read_by_sql_name(self):
        """As #test_the_declarations_are_read_by_row reads the rows."""
        self.assertEqual(
            declared_arrays(COLUMNS)["dumpValues"],
            {"nulls": "nodata", "rowLength": {"call": "raster_width", "args": ["rast"]}},
        )

    def test_the_null_element_of_an_array_is_read_by_sql_name(self):
        """As #test_the_array_layouts_are_read_by_sql_name reads a null mask."""
        self.assertEqual(declared_arrays(COLUMNS)["clusterDBSCAN"], {"nullElement": "4294967295"})

    def test_a_null_element_that_is_no_number_is_refused(self):
        """As #test_an_unknown_source_is_refused refuses a row's column."""
        import jsonschema

        doc = json.loads(COLUMNS.read_text())
        doc["arrays"]["clusterDBSCAN"]["nullElement"] = "UINT32_MAX"
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(doc, json.loads(SCHEMA.read_text()))

    def test_a_row_length_without_its_call_is_refused(self):
        """As #test_an_unknown_source_is_refused refuses a row's column."""
        import jsonschema

        doc = json.loads(COLUMNS.read_text())
        del doc["arrays"]["dumpValues"]["rowLength"]["call"]
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(doc, json.loads(SCHEMA.read_text()))


def _array_idl(layout=None):
    """raster_dump_values over its one-band signature returning double precision[], and
    raster_width, through #attach_array_shapes with the statement `layout`."""
    func = _dump_values(["raster", "integer[]", "boolean"])
    func["sqlSignatures"] = func["sqlSignatures"][1:]
    width = {
        "name": "raster_width",
        "sqlfn": "width",
        "params": [{"name": "rast", "cType": "const Raster *"}],
        "returnType": {"c": "int"},
    }
    idl, n = attach_array_shapes({"functions": [func, width]}, DUMP_VALUES_LAYOUT if layout is None else layout)
    return idl["functions"][0]["sqlSignatures"][0], n


class ArrayShapeTests(unittest.TestCase):
    def test_an_array_states_its_null_mask_and_the_length_of_its_rows(self):
        """As #test_a_stated_source_feeds_its_column feeds a row's column from its statement."""
        sig, n = _array_idl()
        self.assertEqual(n, 1)
        self.assertEqual(sig["arrayShape"], DUMP_VALUES_LAYOUT["dumpValues"])

    def test_an_array_states_the_c_value_of_its_null_elements(self):
        """As #test_an_array_states_its_null_mask_and_the_length_of_its_rows, for an array
        whose NULL elements hold a value of their own."""
        func = {
            "name": "geo_cluster_dbscan",
            "sqlfn": "clusterDBSCAN",
            "params": [{"name": "geoms", "cType": "const GSERIALIZED **"}, {"name": "count", "cType": "int *"}],
            "returnType": {"c": "uint32 *"},
            "sqlSignatures": [{"args": ["geometry[]", "float", "integer"], "ret": "integer[]"}],
        }
        idl, n = attach_array_shapes({"functions": [func]}, {"clusterDBSCAN": {"nullElement": "4294967295"}})
        self.assertEqual(n, 1)
        self.assertEqual(idl["functions"][0]["sqlSignatures"][0]["arrayShape"], {"nullElement": "4294967295"})

    def test_a_null_mask_naming_no_output_array_stops_the_catalog(self):
        """As #test_a_stated_source_naming_no_c_value_stops_the_catalog."""
        layout = {"dumpValues": dict(DUMP_VALUES_LAYOUT["dumpValues"], nulls="values")}
        with self.assertRaisesRegex(ValueError, "dumpValues"):
            _array_idl(layout)

    def test_a_row_length_calling_no_catalog_function_stops_the_catalog(self):
        """As #test_a_stated_source_naming_no_c_value_stops_the_catalog."""
        layout = {
            "dumpValues": dict(DUMP_VALUES_LAYOUT["dumpValues"], rowLength={"call": "raster_cols", "args": ["rast"]})
        }
        with self.assertRaisesRegex(ValueError, "dumpValues"):
            _array_idl(layout)

    def test_a_layout_no_signature_takes_stops_the_catalog(self):
        """As #test_a_stated_source_naming_no_c_value_stops_the_catalog, for a statement
        whose SQL name returns no array."""
        layout = dict(DUMP_VALUES_LAYOUT, pixelValues={"nulls": "nodata"})
        with self.assertRaisesRegex(ValueError, "pixelValues"):
            _array_idl(layout)


SET_VALUES_INPUTS = {
    "setValues": {
        4: {"values": "values", "nulls": "nodata", "rows": "height", "columns": "width", "count": "count"},
        5: {"values": "noset", "rows": "nosetheight", "columns": "nosetwidth", "nullElement": "false"},
    }
}


def _input_idl(inputs=None, args=None):
    """raster_set_values over the signature of setValues, through #attach_input_shapes with
    the statement `inputs`."""
    names = [
        "rast",
        "band",
        "x",
        "y",
        "width",
        "height",
        "values",
        "nodata",
        "noset",
        "nosetwidth",
        "nosetheight",
        "count",
        "keepnodata",
    ]
    func = {
        "name": "raster_set_values",
        "sqlfn": "setValues",
        "params": [{"name": n} for n in names],
        "sqlSignatures": [
            {
                "args": args or ["raster", "integer", "integer", "integer", "float[]", "boolean[]", "boolean"],
                "ret": "raster",
            }
        ],
    }
    idl, n = attach_input_shapes({"functions": [func]}, SET_VALUES_INPUTS if inputs is None else inputs)
    return idl["functions"][0]["sqlSignatures"][0], n


class InputShapeTests(unittest.TestCase):
    """#attach_input_shapes, the arrays a signature takes as #ArrayShapeTests the array a
    signature returns."""

    def test_each_array_states_the_parameters_it_fills(self):
        sig, n = _input_idl()
        self.assertEqual(n, 1)
        self.assertEqual(
            sig["inputShape"], {"4": SET_VALUES_INPUTS["setValues"][4], "5": SET_VALUES_INPUTS["setValues"][5]}
        )

    def test_a_parameter_the_function_lacks_stops_the_catalog(self):
        """As #test_a_null_mask_naming_no_output_array_stops_the_catalog."""
        inputs = {
            "setValues": {
                **SET_VALUES_INPUTS["setValues"],
                5: dict(SET_VALUES_INPUTS["setValues"][5], rows="nosetrows"),
            }
        }
        with self.assertRaisesRegex(ValueError, "setValues"):
            _input_idl(inputs)

    def test_an_argument_that_is_no_array_stops_the_catalog(self):
        with self.assertRaisesRegex(ValueError, "setValues"):
            _input_idl(args=["raster", "integer", "integer", "integer", "float", "boolean[]", "boolean"])

    def test_a_statement_no_signature_takes_stops_the_catalog(self):
        """As #test_a_layout_no_signature_takes_stops_the_catalog."""
        inputs = dict(SET_VALUES_INPUTS, reclass={0: {"values": "values", "rows": "height", "columns": "width"}})
        with self.assertRaisesRegex(ValueError, "reclass"):
            _input_idl(inputs)

    def test_the_layout_states_the_length_of_each_array_it_names(self):
        """The run of `values`, `nodata` and `noset` that #_input_arrays of
        parser/shapeinfer.py counts by `nosetwidth`, the integer after it: the values and
        their nulls are `count` long, the flags as long as their rows times their columns,
        which no one parameter is, so they leave `inputArrays`; an array the layout does
        not name keeps its length."""
        names = [
            "rast",
            "band",
            "x",
            "y",
            "width",
            "height",
            "values",
            "nodata",
            "noset",
            "nosetwidth",
            "nosetheight",
            "count",
            "keepnodata",
            "other",
            "n",
        ]
        run = [
            {
                "param": p,
                "lengthFrom": {"kind": "param", "name": "nosetwidth"},
                "element": {"c": "double", "canonical": "double"},
            }
            for p in ("values", "nodata", "noset")
        ]
        other = {
            "param": "other",
            "lengthFrom": {"kind": "param", "name": "n"},
            "element": {"c": "double", "canonical": "double"},
        }
        func = {
            "name": "raster_set_values",
            "sqlfn": "setValues",
            "params": [{"name": n} for n in names],
            "shape": {"inputArrays": run + [other]},
            "sqlSignatures": [
                {
                    "args": ["raster", "integer", "integer", "integer", "float[]", "boolean[]", "boolean"],
                    "ret": "raster",
                }
            ],
        }
        idl, _ = attach_input_shapes({"functions": [func]}, SET_VALUES_INPUTS)
        arrays = {a["param"]: a["lengthFrom"]["name"] for a in idl["functions"][0]["shape"]["inputArrays"]}
        self.assertEqual(arrays, {"values": "count", "nodata": "count", "other": "n"})

    def test_the_inputs_are_read_by_sql_name(self):
        """As #test_the_array_layouts_are_read_by_sql_name."""
        self.assertEqual(declared_inputs(COLUMNS)["setValues"], SET_VALUES_INPUTS["setValues"])


if __name__ == "__main__":
    unittest.main()
