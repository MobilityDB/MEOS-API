"""The readable name of each ever, always and temporal member (parser/readable.py), tested as
#EnumTextTest of tests/test_enumtext.py tests the text pair of an enumeration: a small catalog
built in the test, the pass applied, the field read back."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from parser.readable import attach_readable_names


def _idl(*names):
    """An object model of one class whose operators take the names given, as #_idl of
    #EnumTextTest builds its enumerations."""
    return {
        "objectModel": {
            "classes": {"Temporal": {"methods": [], "operators": [{"function": n.lower(), "ooName": n} for n in names]}}
        }
    }


def _readable(idl):
    """The readable name of each operator of the class #_idl builds, None for none."""
    ops = idl["objectModel"]["classes"]["Temporal"]["operators"]
    return {e["ooName"]: e.get("readableName") for e in ops}


class ReadableNameTest(unittest.TestCase):
    def test_ever_and_always_spell_out_their_reading(self):
        idl, n = attach_readable_names(_idl("eLessThan", "aIntersects"))
        self.assertEqual(_readable(idl), {"eLessThan": "everLessThan", "aIntersects": "alwaysIntersects"})
        self.assertEqual(n, 2)

    def test_temporal_reads_so_beside_an_ever_or_always_twin(self):
        idl, _ = attach_readable_names(_idl("eEqual", "tEqual", "aDwithin", "tDwithin"))
        self.assertEqual(_readable(idl)["tEqual"], "temporalEqual")
        self.assertEqual(_readable(idl)["tDwithin"], "temporalDwithin")

    def test_the_family_prefix_t_takes_no_reading(self):
        # tAdd, tDistance and tMax have no ever or always twin: their t is the family of the value
        idl, n = attach_readable_names(_idl("eEqual", "tAdd", "tDistance", "tMax"))
        self.assertEqual(_readable(idl), {"eEqual": "everEqual", "tAdd": None, "tDistance": None, "tMax": None})
        self.assertEqual(n, 1)

    def test_a_name_without_the_prefix_takes_no_reading(self):
        idl, n = attach_readable_names(_idl("atTime", "eqValue", "rEGreaterThan", "e"))
        self.assertEqual(set(_readable(idl).values()), {None})
        self.assertEqual(n, 0)

    def test_a_second_pass_states_the_same_names(self):
        idl, _ = attach_readable_names(_idl("eEqual", "tEqual"))
        again, n = attach_readable_names(idl)
        self.assertEqual(_readable(again), {"eEqual": "everEqual", "tEqual": "temporalEqual"})
        self.assertEqual(n, 2)


if __name__ == "__main__":
    unittest.main()
