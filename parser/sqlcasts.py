"""State every cast MobilityDB declares, and the public MEOS function each one calls.

An engine binding (MobilityDuck, the JVM engines, MobilityNebula) registers the casts of the
SQL surface as MobilityDB declares them with ``CREATE CAST``, so ``sqlCasts`` states them
once, in the order of their source and target types:

- ``source`` and ``target``: the two SQL types, each in the one spelling #_type of
  parser/compositions.py gives it (``float`` for ``float8``).
- ``context``: ``implicit`` (``AS IMPLICIT``), ``assignment`` (``AS ASSIGNMENT``) or
  ``explicit`` (neither), the contexts PostgreSQL applies a cast in.
- ``sqlFunction``: the SQL function of ``WITH FUNCTION``, its ``name`` and its ``args``; a
  cast ``WITHOUT FUNCTION`` has none and states ``binary``, its value kept as it is stored.
- ``typmod``: on a cast whose function takes the type modifier after the value
  (``tgeompoint(tgeompoint, integer)``), which only a PostgreSQL column carries.
- ``function``: the public MEOS function the SQL function calls, the one stating the SQL
  function's C wrapper (its ``mdbC`` or another wrapper of its ``@csqlfn``) and one of whose
  signatures takes the SQL function's arguments; a generic wrapper serving several typed
  functions (``Value_to_set``) is told apart by the signature, and among those over the same
  arguments (``Temporal_from_text``) by its SQL name. A cast with no such function, over a type MEOS does not have
  (``int4range``, ``numeric``) or through a wrapper no public function states, has none.

The casts are read under the same built SQL files #_text_casts reads, and each SQL function
from the CREATE FUNCTION statements #sql_statements of parser/sqlfn.py yields.
"""

import re

from parser.compositions import _SCHEMA, _type
from parser.families import built_files
from parser.sqlfn import _bare_type, _meos_to_mdb, _strip_sql_comments, sql_statements

_CAST_STMT = re.compile(
    r"CREATE\s+CAST\s*\(\s*([\w.]+)\s+AS\s+([\w.]+)\s*\)\s*"
    r"(?:(WITHOUT\s+FUNCTION)|WITH\s+FUNCTION\s+([\w.]+)\s*\(([^)]*)\))"
    r"\s*(AS\s+IMPLICIT|AS\s+ASSIGNMENT)?",
    re.I,
)


def _context(clause):
    """The context of a cast from its trailing clause"""
    if not clause:
        return "explicit"
    return "implicit" if clause.split()[-1].lower() == "implicit" else "assignment"


def _functions(idl, sql_src, meos_src=None):
    """{(SQL name, (argument types)): public MEOS function} of every CREATE FUNCTION whose C
    wrapper one public function states with a signature taking those arguments. A function
    states its wrappers in its ``@csqlfn``, read under ``meos_src`` (#_meos_to_mdb), beside the
    first one, its ``mdbC``: ``tjsonb_in`` serves ``Temporal_in`` and ``Temporal_from_text``,
    the wrapper of ``tjsonbFromText``."""
    m2d = _meos_to_mdb(meos_src) if meos_src else {}
    by_wrapper = {}
    for f in idl.get("functions", []):
        if f.get("api") != "public":
            continue
        for w in dict.fromkeys([f.get("mdbC")] + list(m2d.get(f["name"]) or ())):
            if w:
                by_wrapper.setdefault(w, []).append(f)
    stmts, _, _ = sql_statements(sql_src)
    out = {}
    for st in stmts:
        name, argdecls, wrapper = st[0], st[1], st[3]
        args = tuple(_type(_bare_type(a)) for a in argdecls)
        # A wrapper serving several functions over the same arguments (``Temporal_from_text``
        # reads the text of every temporal type) is told apart by the SQL name of the
        # signature, as #attach_alt_sql_names tells a wrapper's signatures apart
        sigs = {
            f["name"]: [s for s in f.get("sqlSignatures") or [] if tuple(_type(a) for a in s.get("args", [])) == args]
            for f in by_wrapper.get(wrapper, [])
        }
        found = {n for n, ss in sigs.items() if any(s.get("sqlName") == name for s in ss)}
        if len(found) != 1:
            found = {n for n, ss in sigs.items() if ss}
        if len(found) == 1:
            out[(name, args)] = found.pop()
    return out


def attach_sql_casts(idl, sql_src, meos_src=None):
    """(idl with its top-level ``sqlCasts`` (module docstring), count, count with a MEOS
    function)"""
    functions = _functions(idl, sql_src, meos_src)
    casts = {}
    for sf in sorted(built_files(sql_src, "*.sql")):
        text = _SCHEMA.sub("", _strip_sql_comments(sf.read_text(errors="ignore")))
        for src, dst, without, fn, fargs, ctx in _CAST_STMT.findall(text):
            entry = {"source": _type(src), "target": _type(dst), "context": _context(ctx)}
            if without:
                entry["binary"] = True
            else:
                args = [_type(a.strip()) for a in fargs.split(",") if a.strip()]
                entry["sqlFunction"] = {"name": fn, "args": args}
                if len(args) > 1:
                    entry["typmod"] = True
                found = functions.get((fn, tuple(args)))
                if found:
                    entry["function"] = found
            casts[(entry["source"], entry["target"])] = entry
    idl["sqlCasts"] = [casts[k] for k in sorted(casts)]
    return idl, len(casts), sum("function" in e for e in casts.values())
