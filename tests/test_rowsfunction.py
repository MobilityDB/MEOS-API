"""Tests for `rowsFunction`: the MEOS function that finds the rows of a function whose SQL
function returns rows, read from @csqlrows.

Plain unittest, no pytest dependency; synthetic sources via a temp dir.
"""

import tempfile
import unittest
from pathlib import Path

from parser.sqlfn import _meos_to_mdb, attach_rows_function

MEOS_C = """
/**
 * @ingroup meos_temporal_transf
 * @brief Return the occurrences of a temporal value that meet a period
 * @csqlfn #Temporal_occurrences()
 * @csqlrows %s
 */
Temporal **
temporal_occurrences(const Temporal *temp, const Set *origins, TimestampTz **occ_origins, int *count)
{
}
"""


def _fn(name, params, ret, api="public", outs=()):
    f = {
        "name": name,
        "api": api,
        "params": [{"name": n, "canonical": c} for n, c in params],
        "returnType": {"canonical": ret},
    }
    if outs:
        f["shape"] = {"outParams": list(outs)}
    return f


INPUTS = [("temp", "const Temporal *"), ("origins", "const Set *")]


def _rows():
    return _fn(
        "temporal_occurrences",
        [*INPUTS, ("occ_origins", "TimestampTz **"), ("count", "int *")],
        "Temporal **",
        outs=("occ_origins", "count"),
    )


class RowsFunctionTests(unittest.TestCase):
    def _attach(self, finder, tag="#temporal_occurrence_origins()", rows=None):
        idl = {"functions": [rows or _rows()] + ([finder] if finder else [])}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x.c").write_text(MEOS_C % tag)
            idl, n, errors = attach_rows_function(idl, d)
        return idl["functions"][0].get("rowsFunction"), n, errors

    def test_the_named_function_is_stated(self):
        finder = _fn("temporal_occurrence_origins", INPUTS, "Set *")
        self.assertEqual(self._attach(finder), ("temporal_occurrence_origins", 1, []))

    def test_the_tag_leaves_the_wrapper_alone(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x.c").write_text(MEOS_C % "#temporal_occurrence_origins()")
            self.assertEqual(_meos_to_mdb(d), {"temporal_occurrences": ["Temporal_occurrences"]})

    def test_a_tag_that_does_not_hold_is_an_error(self):
        good = _fn("temporal_occurrence_origins", INPUTS, "Set *")
        cases = {
            "unknown function": (None, {}),
            "internal function": (_fn("temporal_occurrence_origins", INPUTS, "Set *", api="internal"), {}),
            "other arguments": (_fn("temporal_occurrence_origins", INPUTS[::-1], "Set *"), {}),
            "a missing argument": (_fn("temporal_occurrence_origins", INPUTS[:1], "Set *"), {}),
            "no set": (_fn("temporal_occurrence_origins", INPUTS, "double"), {}),
            "two functions": (good, {"tag": "#temporal_occurrence_origins(), #temporal_occurrence()"}),
            "a tagged function out of the catalog": (good, {"rows": _fn("other", INPUTS, "Set *")}),
        }
        for name, (finder, kw) in cases.items():
            with self.subTest(name):
                value, n, errors = self._attach(finder, **kw)
                self.assertEqual((value, n, len(errors)), (None, 0, 1))


if __name__ == "__main__":
    unittest.main()
