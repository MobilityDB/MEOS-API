"""The SQL functions users call that the catalog does not state.

The engines and the bindings are generated from the catalog, so a SQL function of
MobilityDB it does not state is absent from all of them. Section 5.6 of MobilityDB's
doc/specs/meos-naming.md gives the classes of the functions the catalog leaves out, each
serving PostgreSQL alone; #left_out reads the class of a function from its declaration. A
function outside them that no MEOS function, composition or cast of the catalog states is a
gap, which #unstated_signatures lists.
"""

import re
from pathlib import Path

from parser.families import built_files
from parser.sqlfn import _strip_sql_comments, deprecated_signatures, sql_signature, sql_statements
from parser.typescope import SQL_ALIASES

# The constructors of these types of PostgreSQL build no MEOS type
_PG_GEOMETRIC = {"point", "line", "lseg", "box", "circle", "path", "polygon"}

# The functions whose declaration does not tell their class
_NAMED = {
    "fill_oid_cache": "a step of CREATE EXTENSION",
    "mobilitydbversion": "the version of the extension",
    "mobilitydbfullversion": "the version of the extension",
    "createtrip": "a tool of a benchmark",
    "transformgk": "a tool of a benchmark",
}

_STATEMENT = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?(TYPE|AGGREGATE|OPERATOR|FUNCTION)\b.*?;", re.S | re.I)
_TYPE_FUNCTION = re.compile(r"\b(?:INPUT|OUTPUT|RECEIVE|SEND|TYPMOD_IN|TYPMOD_OUT|ANALYZE)\s*=\s*(\w+)", re.I)
_AGGREGATE_STEP = re.compile(
    r"\b(?:SFUNC|FINALFUNC|COMBINEFUNC|SERIALFUNC|DESERIALFUNC|MSFUNC|MINVFUNC|MFINALFUNC)\s*=\s*(\w+)", re.I
)
_SELECTIVITY = re.compile(r"\b(?:RESTRICT|JOIN)\s*=\s*(\w+)", re.I)
_INDEX_SUPPORT = re.compile(r"\bFUNCTION\s+\d+\s+(?:\([^)]*\)\s*)?(\w+)", re.I)
_PLANNER_SUPPORT = re.compile(r"\bSUPPORT\s+(\w+)", re.I)


def _key(name, args):
    """The name in lower case and the types as #deprecated_signatures spells them."""
    types = (re.sub(r"\s*\(.*\)$", "", (a or "").strip().lower().replace("@extschema@.", "")) for a in args)
    return name.lower(), tuple(SQL_ALIASES.get(t, t) for t in types)


def called_by_postgresql(sql_src):
    """The names PostgreSQL calls by itself, in lower case: those a type, an aggregate, an
    operator, an operator class or a SUPPORT clause names."""
    patterns = {
        "TYPE": (_TYPE_FUNCTION,),
        "AGGREGATE": (_AGGREGATE_STEP,),
        "OPERATOR": (_SELECTIVITY, _INDEX_SUPPORT),
        "FUNCTION": (_PLANNER_SUPPORT,),
    }
    names = set()
    for sf in sorted(built_files(Path(sql_src), "*.sql")):
        for m in _STATEMENT.finditer(_strip_sql_comments(sf.read_text(errors="ignore"))):
            for pattern in patterns[m.group(1).upper()]:
                names.update(n.lower() for n in pattern.findall(m.group(0)))
    return names


def left_out(name, args, ret, wrapper, postgresql=frozenset(), deprecated=frozenset()):
    """The class of section 5.6 a SQL function falls in, or None for one users call."""
    key = _key(name, args)
    result = _key("", [ret])[1][0]
    if name.endswith("Opr") and (wrapper or "").endswith("_opr"):
        return "the procedure of an operator"
    if key[0] in postgresql or "internal" in key[1] or result == "internal":
        return "a function PostgreSQL calls by itself"
    if result == "trigger":
        return "a trigger"
    if "regclass" in key[1]:
        return "an estimate of the PostgreSQL planner"
    if result in _PG_GEOMETRIC and key[0] == result:
        return "a constructor of a type of PostgreSQL"
    if name.startswith("_"):
        return "an internal function"
    if key in deprecated:
        return "a deprecated name"
    return _NAMED.get(key[0])


def stated_signatures(idl):
    """The signatures the functions, the compositions and the casts of the catalog state."""
    stated = set()
    for f in idl["functions"]:
        for s in f.get("sqlSignatures") or ():
            stated.add(_key(s.get("sqlName") or f["sqlfn"], s["args"]))
    stated.update(_key(s["sqlName"], s["args"]) for s in idl.get("compositions") or ())
    casts = (c.get("sqlFunction") for c in idl.get("sqlCasts") or ())
    stated.update(_key(c["name"], c["args"]) for c in casts if c)
    return stated


def unstated_signatures(idl, sql_src):
    """(left out, unstated) of the SQL functions under `sql_src`: how many signatures fall
    in each class of section 5.6, and the signature, as text, of each one users call that
    `idl` does not state."""
    stmts, vocab, composites = sql_statements(sql_src)
    stated = stated_signatures(idl)
    postgresql = called_by_postgresql(sql_src)
    deprecated = deprecated_signatures(sql_src)["function"]
    classes, gaps, seen = {}, [], set()
    for name, argdecls, ret, wrapper, retset, _ in stmts:
        sig = sql_signature(name, argdecls, ret, retset, vocab, composites)
        key = _key(name, sig["args"])
        if key in seen:
            continue
        seen.add(key)
        cls = left_out(name, sig["args"], ret, wrapper, postgresql, deprecated)
        if cls:
            classes[cls] = classes.get(cls, 0) + 1
        elif key not in stated:
            gaps.append(f"{name}({', '.join(sig['args'])}) -> {ret}")
    return classes, sorted(gaps)
