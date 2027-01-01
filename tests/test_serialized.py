"""Tests for ``bytes``: the function reading or writing a value SQL holds as ``bytea``.

Plain unittest, no pytest dependency; synthetic functions, built as those of the tests of
#attach_rows_function are.
"""

import unittest

from parser.serialized import attach_serialized


def _fn(name, ret, params, *sigs):
    f = {
        "name": name,
        "api": "public",
        "returnType": {"c": ret},
        "params": [{"name": n, "cType": c} for n, c in params],
    }
    if sigs:
        f["sqlSignatures"] = [{"args": a, "ret": r} for a, r in sigs]
    return f


def _pair(stem, cls):
    return [
        _fn(f"{stem}_deserialize", f"{cls} *", [("bytes", "const uint8 *"), ("size", "size_t")]),
        _fn(f"{stem}_serialize", "uint8 *", [("stats", f"const {cls} *"), ("size_out", "size_t *")]),
        _fn(f"{stem}_free", "void", [("stats", f"{cls} *")]),
    ]


PAIRS = [
    *_pair("span_stats", "SpanStats"),
    *_pair("temporal_stats", "TemporalStats"),
    *_pair("geo_stats", "NDStats"),
    *_pair("tspatial_stats", "NDStats"),
]


def _attach(*fns):
    idl, count, errors = attach_serialized({"functions": [*PAIRS, *fns]})
    return {f["name"]: f for f in idl["functions"]}, count, errors


def _decoders(f):
    return [p.get("bytes", {}).get("decoder") for p in f["params"]]


class SerializedTest(unittest.TestCase):
    def test_a_parameter_reads_with_the_pair_of_its_class(self):
        fns, count, errors = _attach(
            _fn(
                "span_stats_sel",
                "double",
                [("stats", "const SpanStats *"), ("oper", "MeosOper"), ("s", "const Span *")],
                (["bytea", "text", "intspan"], "float"),
                (["bytea", "text", "tstzspan"], "float"),
            )
        )
        self.assertEqual(_decoders(fns["span_stats_sel"]), ["span_stats_deserialize", None, None])
        self.assertNotIn("bytes", fns["span_stats_sel"]["returnType"])
        self.assertEqual((count, errors), (1, []))

    def test_the_name_of_the_function_decides_between_two_pairs(self):
        """The two readers of NDStats refuse each other's bytes."""
        one = [("stats", "const NDStats *"), ("oper", "MeosOper"), ("bbox", "const STBox *")]
        two = [
            ("space1", "const NDStats *"),
            ("time1", "const TemporalStats *"),
            ("oper", "MeosOper"),
            ("space2", "const NDStats *"),
            ("time2", "const TemporalStats *"),
        ]
        fns, _, errors = _attach(
            _fn("geo_stats_sel", "double", one, (["bytea", "text", "stbox"], "float")),
            _fn("tspatial_stats_joinsel", "double", two, (["bytea", "bytea", "text", "bytea", "bytea"], "float")),
        )
        self.assertEqual(_decoders(fns["geo_stats_sel"]), ["geo_stats_deserialize", None, None])
        side = ["tspatial_stats_deserialize", "temporal_stats_deserialize"]
        self.assertEqual(_decoders(fns["tspatial_stats_joinsel"]), [*side, None, *side])
        self.assertEqual(errors, [])

    def test_a_result_writes_with_the_pair_of_its_class(self):
        fns, _, _ = _attach(
            _fn("temporal_stats_time", "SpanStats *", [("stats", "const TemporalStats *")], (["bytea"], "bytea")),
            _fn("geo_stats_finalfn", "NDStats *", [("state", "const StatsState *")], (["internal"], "bytea")),
        )
        self.assertEqual(_decoders(fns["temporal_stats_time"]), ["temporal_stats_deserialize"])
        self.assertEqual(
            fns["temporal_stats_time"]["returnType"]["bytes"],
            {"encoder": "span_stats_serialize", "free": "span_stats_free"},
        )
        self.assertEqual(
            fns["geo_stats_finalfn"]["returnType"]["bytes"],
            {"encoder": "geo_stats_serialize", "free": "geo_stats_free"},
        )
        self.assertEqual(_decoders(fns["geo_stats_finalfn"]), [None])

    def test_the_value_read_is_released_by_the_function_of_its_pair(self):
        fns, _, _ = _attach(
            _fn("temporal_stats_time", "SpanStats *", [("stats", "const TemporalStats *")], (["bytea"], "bytea")),
            _fn("geo_stats_sel", "double", [("stats", "const NDStats *")], (["bytea"], "float")),
        )
        self.assertEqual(fns["temporal_stats_time"]["params"][0]["bytes"]["free"], "temporal_stats_free")
        self.assertEqual(fns["geo_stats_sel"]["params"][0]["bytes"]["free"], "geo_stats_free")

    def test_a_pair_without_a_release_is_refused(self):
        """A function of the name of the release taking more than the value is none."""
        sel = _fn("other_stats_sel", "double", [("stats", "const Other *")], (["bytea"], "float"))
        pair = _pair("other_stats", "Other")
        for fns in (pair[:2], [*pair[:2], _fn("other_stats_free", "void", [("s", "Other *"), ("n", "int")])]):
            out, count, errors = _attach(*fns, sel)
            self.assertEqual(len(errors), 1)
            self.assertNotIn("bytes", out["other_stats_sel"]["params"][0])

    def test_a_function_without_bytea_states_nothing(self):
        """An aggregate state is an internal argument, and a function no SQL function calls
        takes the value itself."""
        fns, count, errors = _attach(
            *_pair("statsstate", "StatsState"),
            _fn("stats_combinefn", "StatsState *", [("s1", "StatsState *")], (["internal"], "internal")),
            _fn("span_stats_free", "void", [("stats", "SpanStats *")]),
        )
        self.assertEqual(_decoders(fns["stats_combinefn"]) + _decoders(fns["span_stats_free"]), [None, None])
        self.assertEqual((count, errors), (0, []))

    def test_signatures_that_do_not_say_which_value_is_a_bytea_are_refused(self):
        both = [("stats1", "const SpanStats *"), ("stats2", "const SpanStats *")]
        _, _, errors = _attach(_fn("span_stats_joinsel", "double", both, (["bytea", "text"], "float")))
        self.assertEqual(len(errors), 1)
        _, _, errors = _attach(_fn("other_sel", "double", [("s", "const NDStats *")], (["bytea"], "float")))
        self.assertEqual(len(errors), 1)


if __name__ == "__main__":
    unittest.main()
