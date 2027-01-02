"""Attach the SQL-name map (@sqlfn / @sqlop) to the MEOS-API catalog.

The catalog carries MEOS-C function names + C signatures, but bindings that
emit a SQL/UDF surface (MobilityDB SQL, MobilitySpark UDFs, MobilityDuck, …)
need the user-facing SQL name and operator. Both are machine-extractable from
the doxygen tag chain that already pervades the source:

  MEOS-C fn  --@csqlfn #MobilityDB_C()-->  MobilityDB-C wrapper
  MobilityDB-C wrapper  --@sqlfn sqlName() / @sqlop @p <op>-->  SQL name + op

So: in meos/src `@csqlfn #Wrapper()` sits above the MEOS-C function (→ MEOS-C →
Wrapper); in mobilitydb/src `@sqlfn name()` + `@sqlop @p <op>` sit above
`Datum Wrapper(PG_FUNCTION_ARGS)` (→ Wrapper → name, op). Join on Wrapper.

Adds per function (when the chain resolves): `sqlfn`, `sqlop`, `mdbC`.
"""

import json
import re
from itertools import permutations
from pathlib import Path

from parser.families import built_files
from parser.shapeinfer import _out_count_param
from parser.typescope import (
    C_BASE_TYPES,
    SQL_ALIASES,
    TypeFacts,
    declared_scopes,
    read_bodies,
    require_scopes,
    scoped_signatures,
    sql_spellings,
)

# A @csqlfn tag carries one OR MORE #Wrapper() references — comma- or
# space-separated, and possibly continued across doxygen lines — because a single
# MEOS function can back several wrappers (the ever/always pair eDisjoint/aDisjoint
# share one ea_* function; the shift/scale/shift_scale trio share one C function).
# The tag value runs from @csqlfn up to the next doxygen tag or the comment close.
_CSQLFN = re.compile(r"@csqlfn\b")
_CSQLFN_REF = re.compile(r"#(\w+)\s*\(\)")
_CSQLFN_END = re.compile(r"@\w|\*/")
# @csqlaggfn names the SQL AGGREGATE(s) a transition/combine/final function
# implements, following the standard PostgreSQL aggregate model
# (<aggregate>Transition / Combine / Final). Unlike @csqlfn — which points at a PG
# wrapper that then carries the @sqlfn (two hops) — @csqlaggfn is ONE hop: the
# #Name() reference IS the SQL aggregate-role name (#setUnionTransition()). A member
# shared by two aggregates (the spanset union finalfn) carries both, so collect all
# references (reusing _CSQLFN_REF / _CSQLFN_END, the same value grammar).
_CSQLAGGFN = re.compile(r"@csqlaggfn\b")
# @csqlrows, on a MEOS function whose SQL function returns rows, names the MEOS function
# that finds these rows without building them (#temporal_occurrence_origins() on
# temporal_occurrences). One hop, the same value grammar.
_CSQLROWS = re.compile(r"@csqlrows\b")
# After the doxygen close, the MEOS-C definition. The return type may sit on its
# own line (`bool\nleft_tpcbox_tpcbox(`) OR on the same line as the name
# (`bool tpcbox_eq(const TPCBox *box1, ...)`, the one-line predicate style). Match
# both: an optional return-type line, then an optional same-line type prefix
# (word/space/`*` only), then `name(`. Without the same-line case a one-line def is
# not matched and its @csqlfn silently attaches to the NEXT matchable definition,
# collapsing several wrappers onto one MEOS function (the tpcbox_eq..ge comparison
# operators lost their SQL name that way).
_FNDEF = re.compile(r"\*/\s*\n(?:[^\n(){};=]+\n)?(?:[\w\s*]+?\s)?(\w+)\s*\(")
_SQLFN = re.compile(r"@sqlfn\s+(\w+)\s*\(\)")
# @sqlaggfn names the SQL AGGREGATE a PG wrapper serves, on the wrapper of one of
# its transition/combine/final members. It is the aggregate counterpart of
# @sqlfn on the SAME block: @sqlfn states the CREATE FUNCTION the wrapper backs
# (tcount_transfn), @sqlaggfn the CREATE AGGREGATE that function implements
# (tCount). Without it the aggregate name has nowhere to live but @sqlfn, which
# then holds a name no CREATE FUNCTION carries and leaves a consumer to tell an
# aggregate from a function by the C symbol's suffix. Same value grammar as
# @sqlfn — bare `name()`, never `#Name()` — so a block may name several.
_SQLAGGFN = re.compile(r"@sqlaggfn\s+(\w+)\s*\(\)")
# The operator stops at a comma, mirroring `_SQLFN`'s `(\w+)\s*\(\)`: a block naming several
# SQL functions lists their operators the same comma-separated way
# (`@sqlop @p ->, @p ->>` beside `@sqlfn a(), b()`), and a PostgreSQL operator name never
# contains a comma. `(\S+)` ran past it and published the comma as part of the operator.
_SQLOP = re.compile(r"@sqlop\s+@p\s+([^\s,]+)")
_DATUM = re.compile(r"Datum\s+(\w+)\s*\(\s*PG_FUNCTION_ARGS")
# Every value of a tag that lists several, on the tag's own line: the names of
# `@sqlfn a(), b()` and `@sqlaggfn a(), b()`, and the operators of `@sqlop @p ->, @p ->>`.
# `_SQLFN`, `_SQLAGGFN` and `_SQLOP` find the tag, and its first value, as before.
_TAG_NAME = re.compile(r"(\w+)\s*\(\)")
_TAG_OP = re.compile(r"@p\s+([^\s,]+)")


def _tag_list(text, start, value):
    """The values `value` matches on the line of the tag starting at `start`."""
    end = text.find("\n", start)
    line = text[start : end if end != -1 else len(text)]
    return value.findall(line[line.index(" ") :]) if " " in line else []


# `CREATE [OR REPLACE] FUNCTION name(` — the SQL-facing signature; the wrapper it
# binds is in the trailing `AS 'MODULE_PATHNAME', '<Wrapper>'`.
_CREATE_FN = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(\w+)\s*\(", re.I)
_AS_WRAPPER = re.compile(r"AS\s+'[^']*'\s*,\s*'(\w+)'", re.I)
# The body of a function with no C symbol: `AS 'SELECT ...'` (quotes doubled inside)
# or `AS $$ SELECT ... $$`.
_AS_BODY = re.compile(r"\bAS\s+(?:'((?:[^']|'')*)'|\$\$(.*?)\$\$)", re.I | re.S)
# A CREATE FUNCTION attribute that may follow RETURNS <type> before the body.
_RET_ATTR = re.compile(
    r"\b(?:SUPPORT|LANGUAGE|WINDOW|IMMUTABLE|STABLE|VOLATILE|LEAKPROOF|CALLED|RETURNS\s+NULL|"
    r"STRICT|SECURITY|PARALLEL|COST|ROWS|TRANSFORM|SET)\b",
    re.I,
)


def _split_top_commas(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return out


_ARGMODE = re.compile(r"^(?:IN|OUT|INOUT|VARIADIC)\s+", re.I)
# The argument modes naming a column of the row a function returns: PostgreSQL
# declares a record-returning function's columns as OUT (or INOUT) arguments.
_OUTMODE = re.compile(r"^(?:OUT|INOUT)\s+", re.I)
# `CREATE TYPE name AS (` — a composite type, whose members are the columns of the
# row a function returning it gives.
_CREATE_COMPOSITE = re.compile(r"CREATE\s+TYPE\s+(\w+)\s+AS\s*\(", re.I)


def _arg_default(decl):
    """The literal default expression of an arg declaration, or None for a required arg.
    Complement of `_bare_type` (same split, the other side): `integer DEFAULT 0` -> `0`,
    `text DEFAULT NULL` -> `NULL`, `float` -> None. Kept verbatim from the SQL source
    (no interpretation) so a consumer of an optional trailing arg has its omitted value."""
    a = _ARGMODE.sub("", decl.strip())
    parts = re.split(r"\bDEFAULT\b|=", a, maxsplit=1, flags=re.I)
    return parts[1].strip() if len(parts) > 1 and parts[1].strip() else None


def _bare_type(decl):
    """A CREATE FUNCTION arg declaration with its argmode and DEFAULT / `= expr` clause
    stripped — leaving `[argname] argtype`, argtype possibly multi-word (double precision)."""
    a = _ARGMODE.sub("", decl.strip())
    return re.split(r"\bDEFAULT\b|=", a, maxsplit=1, flags=re.I)[0].strip()


def _is_in_arg(decl):
    """Whether a CREATE FUNCTION argument is passed by the caller: every mode but OUT."""
    return not re.match(r"^OUT\s+", decl.strip(), re.I)


def _column(decl):
    """`(name, type)` of a column declaration: an OUT argument (`OUT i integer`) or a
    composite member (`value integer`, `times bigint[]`)."""
    name, _, typ = _bare_type(decl).partition(" ")
    return name, " ".join(typ.split())


def _composite_types(text):
    """Yield (typeName, [(column, type), ...]) for every composite type in `text`."""
    for m in _CREATE_COMPOSITE.finditer(text):
        i, depth = m.end(), 1
        while i < len(text) and depth:
            depth += (text[i] == "(") - (text[i] == ")")
            i += 1
        yield m.group(1), [_column(c) for c in _split_top_commas(text[m.end() : i - 1]) if c.strip()]


def _arg_type(decl, vocab):
    """The concrete SQL type of one argument, resolved MECHANICALLY (no hardcoded type
    list). `vocab` is the .in.sql's own type surface, gathered from the unambiguous
    positions (single-token bare args + every RETURNS clause). The type is the longest
    trailing run of tokens that is in `vocab`; any leading tokens are the optional
    argument NAME (`dist float` -> float, `lowerInc boolean` -> boolean)."""
    a = _bare_type(decl)
    if not a or a in vocab:
        return a
    toks = a.split()
    for k in range(len(toks)):
        cand = " ".join(toks[k:])
        if cand in vocab:
            return cand
    return toks[-1] if toks else a


def _strip_sql_comments(text):
    """`text` with its SQL comments blanked and every newline kept.

    The SQL counterpart of #strip_comments of parser/temporaltypes.py: a
    `-- comment` runs to the end of its line and a `/* comment */` to its close,
    PostgreSQL nesting one block comment inside another. A string literal is
    stepped over, its quote doubled inside it (`'it''s'`), so a comment opener
    in a literal stays part of the literal. A statement commented out is no
    declaration, and a commented line inside one is no part of it."""
    out, i, n = [], 0, len(text)
    while i < n:
        if text.startswith("--", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            out.append(" " * (end - i))
            i = end
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            out.append(re.sub(r"[^\n]", " ", text[i:j]))
            i = j
        elif text[i] == "'":
            j = i + 1
            while j < n:
                if text[j] == "'":
                    if text.startswith("''", j):
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _create_fn_stmts(text, bodies=False, strict=False):
    """Yield (sqlName, [raw arg decls], returnType|None, wrapper|None, retSet) for every
    CREATE FUNCTION in `text`, each parsed STATEMENT-BOUNDED (to its terminating `;`).
    returnType is the type of one returned row; retSet is True for `RETURNS SETOF`,
    PostgreSQL's `proretset`, a function returning any number of such rows.
    Bounding to the `;` is what stops a `LANGUAGE SQL` default-arg overload (whose own
    `AS 'SELECT ...'` has no C symbol) from bleeding its RETURNS/AS across the boundary
    into the next C-backed statement — the cross-statement mis-attribution that produced
    garbage return types. wrapper is None for a LANGUAGE SQL / $$ body (no C symbol).
    With `bodies`, each tuple ends with that body, read from the same `AS` clause
    #_AS_WRAPPER reads a C symbol from, its quotes undoubled; None for a function
    with a C symbol. With `strict`, each tuple ends with whether the function is STRICT
    (`RETURNS NULL ON NULL INPUT`), PostgreSQL's `proisstrict`: a strict function answers
    NULL for a NULL argument without calling its wrapper."""
    for m in _CREATE_FN.finditer(text):
        sqlname = m.group(1)
        i, depth, start = m.end(), 1, m.end()
        while i < len(text) and depth:
            depth += (text[i] == "(") - (text[i] == ")")
            i += 1
        arg_close = i - 1
        semi = text.find(";", i)
        tail = text[i : semi if semi != -1 else len(text)]  # ') RETURNS <t> AS ...'
        wm = _AS_WRAPPER.search(tail)
        wrapper = wm.group(1) if wm else None
        rm = re.match(r"\s*RETURNS\s+(SETOF\s+)?(.+?)\s+AS\b", tail, re.I | re.S)
        ret = " ".join(rm.group(2).split()) if rm else None
        retset = bool(rm and rm.group(1))
        if ret:
            # PostgreSQL lets the function attributes come in any order, so an
            # attribute may sit between RETURNS and AS rather than after the body.
            # MobilityDB writes SUPPORT after `AS 'MODULE_PATHNAME'` everywhere but
            # `aTouches(tcbuffer, cbuffer)`, which puts it first and so parsed as the
            # return type `boolean SUPPORT tspatial_supportfn`. Keep only the type.
            ret = _RET_ATTR.split(ret, maxsplit=1)[0].strip() or ret
        argdecls = [a for a in _split_top_commas(text[start:arg_close]) if a.strip()]
        if strict:
            yield (
                sqlname,
                argdecls,
                ret,
                wrapper,
                retset,
                bool(re.search(r"\bSTRICT\b|\bRETURNS\s+NULL\s+ON\s+NULL\s+INPUT\b", tail, re.I)),
            )
            continue
        if not bodies:
            yield sqlname, argdecls, ret, wrapper, retset
            continue
        bm = None if wrapper else _AS_BODY.search(tail)
        body = None
        if bm:
            body = bm.group(1).replace("''", "'") if bm.group(1) is not None else bm.group(2)
        yield sqlname, argdecls, ret, wrapper, retset, body


def _wrapper_sql_sigs(sql_src):
    """MobilityDB-C wrapper name -> list of per-overload SQL signatures
    {sqlName, args:[type,...], required, ret, retSet, columns}, straight from the CREATE FUNCTION
    statements. The .in.sql CREATE FUNCTION set IS the exact SQL registration surface,
    so a binding emits ONE registration per signature over the concrete arg types with
    NO type-scope heuristic — e.g. `minInstant` lands on exactly its four overloads
    {tint,tbigint,tfloat,ttext}, never over tbool or the geo types. `required` counts the
    non-DEFAULT args (args beyond it are SQL-optional); `ret` is the concrete SQL subtype
    the polymorphic `Temporal *` C return loses. `args` are the arguments a caller
    passes; the OUT arguments are no input but the columns of the row returned, and
    `columns` lists them, or the members of the composite type returned, as
    (name, type) pairs, None for a function returning one value. Two passes: gather
    the type vocabulary and the composite types, then resolve every arg's type
    against the vocabulary. A signature MobilityDB keeps under a deprecated name
    (#deprecated_signatures) is none of them, as it is no composition of
    #attach_compositions: a binding projects the one it renames."""
    from parser.compositions import _type

    out = {}
    stmts, vocab, composites = sql_statements(sql_src)
    deprecated = deprecated_signatures(sql_src)["function"]
    for sqlname, argdecls, ret, wrapper, retset, _ in stmts:
        if wrapper is None:
            continue  # LANGUAGE SQL / $$ body — no C symbol
        sig = sql_signature(sqlname, argdecls, ret, retset, vocab, composites)
        if (sqlname.lower(), tuple(_type(a) for a in sig["args"])) not in deprecated:
            out.setdefault(wrapper, []).append(sig)
    return out


def _wrapper_sql_strict(sql_src):
    """MobilityDB-C wrapper name -> {(sqlName, args, ret, retSet): STRICT} for each of its
    SQL signatures, the signatures #_wrapper_sql_sigs reads, keyed as #_signature_wrapper
    matches a catalog signature to the CREATE FUNCTION stating it."""
    out = {}
    _, vocab, composites = sql_statements(sql_src)
    sql_src = Path(sql_src)
    if not sql_src.exists():
        return out
    for sf in sorted(built_files(sql_src, "*.sql")):
        text = _strip_sql_comments(sf.read_text(errors="ignore"))
        for sqlname, argdecls, ret, wrapper, retset, strict in _create_fn_stmts(text, strict=True):
            if wrapper is None:
                continue
            s = sql_signature(sqlname, argdecls, ret, retset, vocab, composites)
            out.setdefault(wrapper, {})[(s["sqlName"], tuple(s["args"]), s["ret"], s["retSet"])] = strict
    return out


_COMMENT_DEPRECATED = re.compile(
    r"COMMENT\s+ON\s+(FUNCTION|AGGREGATE)\s+(?:@extschema@\.)?(\w+)\s*\(([^)]*)\)\s+IS\s+'Deprecated", re.I
)


def deprecated_signatures(sql_src):
    """{"function": {(name, (type, ...))}, "aggregate": {...}} of every SQL function and
    aggregate MobilityDB comments as deprecated (`COMMENT ON AGGREGATE spanUnion(intspanset)
    IS 'Deprecated, removed in MobilityDB 1.5: ...'`): a name kept for the users of an
    earlier release, which no binding projects. The name is lower-cased and each type spelt
    as #_type of parser/compositions.py spells it, so the key matches a statement's."""
    out = {"function": set(), "aggregate": set()}
    sql_src = Path(sql_src)
    if not sql_src.exists():
        return out
    for sf in sorted(built_files(sql_src, "*.sql")):
        for kind, name, args in _COMMENT_DEPRECATED.findall(sf.read_text(errors="ignore")):
            types = tuple(
                SQL_ALIASES.get(t, t)
                for t in (
                    re.sub(r"\s*\(.*\)$", "", a.strip().lower().replace("@extschema@.", ""))
                    for a in args.split(",")
                    if a.strip()
                )
            )
            out[kind.lower()].add((name.lower(), types))
    return out


def sql_statements(sql_src):
    """(statements, type vocabulary, composite types) of the CREATE FUNCTION statements
    under `sql_src`, each statement as #_create_fn_stmts yields it with its body. The
    vocabulary holds every RETURNS type and every single-token argument type, so an
    argument's type is read against it (#_arg_type). The composite types are those the
    SQL creates and those of another extension a function returns (#declared_composites)."""
    stmts, vocab, composites = [], set(), dict(declared_composites())
    sql_src = Path(sql_src)
    if not sql_src.exists():
        return stmts, vocab, composites
    for sf in sorted(built_files(sql_src, "*.sql")):
        text = _strip_sql_comments(sf.read_text(errors="ignore"))
        composites.update(_composite_types(text))
        for stmt in _create_fn_stmts(text, bodies=True):
            stmts.append(stmt)
            argdecls, ret = stmt[1], stmt[2]
            table = _table_columns(ret)
            if table:
                vocab.update(t for _, t in table)  # each column of RETURNS TABLE is a type
            elif ret:
                vocab.add(ret)  # a RETURNS clause is always a type
            for a in argdecls:
                bt = _bare_type(a)
                if bt and " " not in bt:
                    vocab.add(bt)  # a single-token arg is always a type
    return stmts, vocab, composites


def _table_columns(ret):
    """The `(name, type)` columns of a `RETURNS TABLE (...)` clause, or None for any other
    return type."""
    m = re.match(r"TABLE\s*\((.*)\)$", ret or "", re.I | re.S)
    return [_column(c) for c in _split_top_commas(m.group(1)) if c.strip()] if m else None


def sql_signature(sqlname, argdecls, ret, retset, vocab, composites):
    """The SQL signature {sqlName, args, required, argDefaults, ret, retSet, columns} a
    CREATE FUNCTION states, as #_wrapper_sql_sigs lists it. `RETURNS TABLE (...)` is
    PostgreSQL's set of rows whose columns are its OUT arguments: a set of `record`, or of
    the type of its one column, as `pixelAsPoints` returns its rows `(geom, val, x, y)`."""
    table = _table_columns(ret)
    if table:
        ret, retset = ("record" if len(table) > 1 else table[0][1]), True
    indecls = [a for a in argdecls if _is_in_arg(a)]
    outcols = [_column(_OUTMODE.sub("", a.strip())) for a in argdecls if _OUTMODE.match(a.strip())]
    columns = table or outcols or composites.get(ret)
    return {
        "sqlName": sqlname,
        "args": [_arg_type(a, vocab) for a in indecls],
        "required": sum(1 for a in indecls if not re.search(r"\bDEFAULT\b", a, re.I)),
        "argDefaults": [_arg_default(a) for a in indecls],
        "ret": ret,
        "retSet": retset,
        "columns": columns if columns and len(columns) > 1 else None,
    }


def _meos_definition_files(meos_src):
    """Every C file that defines a public MEOS function: meos/src, and the pgtypes library beside
    it at the repository root, whose base-type functions (jsonb_to_text, interval_make, ...) the
    public pg_*.h headers declare and run.py's #_public_pgtypes_headers parses. The tags of a function
    sit on its definition, so a reader of tags walks wherever a definition can be."""
    src = Path(meos_src)
    for root in (src, src.parent.parent / "pgtypes"):
        if root.is_dir():
            yield from root.rglob("*.c")


def _meos_tag_names(meos_src, tag):
    """MEOS-C function name -> ordered list of the names its ``tag`` references as
    ``#Name()``. ``tag`` is the compiled tag (#_CSQLFN, #_CSQLAGGFN, #_CSQLROWS); its value
    runs to the next tag or the close of the comment, and belongs to the definition that
    follows the comment."""
    out = {}
    for cf in _meos_definition_files(meos_src):
        text = cf.read_text(errors="ignore")
        for m in tag.finditer(text):
            tail = text[m.end() :]
            end = _CSQLFN_END.search(tail)
            names = _CSQLFN_REF.findall(tail[: end.start()] if end else tail)
            fm = _FNDEF.search(text, m.end()) if names else None
            if not fm:
                continue
            lst = out.setdefault(fm.group(1), [])
            lst.extend(nm for nm in dict.fromkeys(names) if nm not in lst)
    return out


def _meos_to_mdb(meos_src):
    """MEOS-C function name -> ordered list of MobilityDB-C wrapper names (from
    @csqlfn). One MEOS function can back more than one wrapper — the ever/always
    pair eDisjoint/aDisjoint share a single ea_* function tagged
    `@csqlfn #Edisjoint_…() #Adisjoint_…()` — so each @csqlfn carries one or more
    #Wrapper() references; collect them all (mirrors _mdb_to_sql collecting every
    @sqlfn rather than the first)."""
    return _meos_tag_names(meos_src, _CSQLFN)


def _meos_agg_names(meos_src):
    """MEOS-C aggregate function name -> ordered list of SQL aggregate-role names
    (from @csqlaggfn). One hop: the #Name() references ARE the SQL names
    (#setUnionTransition()), so there is no wrapper indirection to resolve — unlike
    _meos_to_mdb, whose #Wrapper() references need a second _mdb_to_sql hop. A member
    shared by two aggregates (spanset_union_finalfn) carries several names."""
    return _meos_tag_names(meos_src, _CSQLAGGFN)


def _mdb_to_sql(mdb_src):
    """MobilityDB-C wrapper name -> ordered list of (sqlfn, sqlop).

    A shared PG wrapper can carry more than one @sqlfn (e.g. Temporal_derivative
    is exposed as both derivative() and speed()), so collect ALL of them rather
    than the first — otherwise the mapped SQL name is order-dependent.
    """
    out = {}
    for cf in built_files(mdb_src, "*.c"):
        text = cf.read_text(errors="ignore")
        for m in _SQLFN.finditer(text):
            # @sqlop lives in the SAME doxygen block (before the closing */).
            close = text.find("*/", m.end())
            block = text[m.start() : close] if close != -1 else text[m.start() : m.start() + 800]
            op = _SQLOP.search(block)
            # A block naming several SQL functions lists their operators in the same
            # order, `@sqlop @p ->, @p ->>` beside `@sqlfn a(), b()`: the i-th name
            # takes the i-th operator.
            ops = _tag_list(block, op.start(), _TAG_OP) if op else []
            dm = _DATUM.search(text, close if close != -1 else m.end())
            if dm:
                lst = out.setdefault(dm.group(1), [])
                for i, sqlfn in enumerate(_tag_list(text, m.start(), _TAG_NAME)):
                    entry = (sqlfn, ops[i] if i < len(ops) else None)
                    if entry not in lst:
                        lst.append(entry)
    return out


def _mdb_to_agg(mdb_src):
    """MobilityDB-C wrapper name -> ordered list of SQL aggregate names.

    Mirrors `_mdb_to_sql` on the @sqlaggfn tag: the same doxygen block carries
    @sqlfn for the CREATE FUNCTION and @sqlaggfn for the CREATE AGGREGATE, so a
    wrapper resolves to both without either name displacing the other. A member
    shared by several aggregates lists them, and duplicates collapse."""
    out = {}
    for cf in built_files(mdb_src, "*.c"):
        text = cf.read_text(errors="ignore")
        for m in _SQLAGGFN.finditer(text):
            close = text.find("*/", m.end())
            dm = _DATUM.search(text, close if close != -1 else m.end())
            if dm:
                lst = out.setdefault(dm.group(1), [])
                for name in _tag_list(text, m.start(), _TAG_NAME):
                    if name not in lst:
                        lst.append(name)
    return out


_DOXY_BLOCK = re.compile(r"/\*\*.*?\*/", re.S)


def _meos_direct_sql(meos_src):
    """MEOS-C function name -> (sqlfn|None, sqlop|None) from a DIRECT @sqlfn /
    @sqlop tag in meos/src — one hop, mirroring @csqlaggfn. This is the tag form
    for a surface whose PostgreSQL registration is DEFERRED to a host extension
    (the h3index scalar functions defer to h3-pg), so no PG wrapper exists to
    carry the tag: the canonical SQL name lives with the MEOS function itself.
    A block that also carries @csqlfn keeps the two-hop wrapper chain (skipped
    here), and attach_sqlfn_map consults this map ONLY for functions the wrapper
    chain did not resolve — fill-only, never an override."""
    out = {}
    for cf in _meos_definition_files(meos_src):
        text = cf.read_text(errors="ignore")
        for bm in _DOXY_BLOCK.finditer(text):
            block = bm.group(0)
            if "@csqlfn" in block or "@csqlaggfn" in block:
                continue
            # Anchor on @sqlfn exactly as the wrapper-side scan does (_mdb_to_sql):
            # an @sqlop-only block carries no SQL NAME and stays out of the map on
            # both sides, so the fallback restores names without inventing new
            # operator-only attributions.
            sm = _SQLFN.search(block)
            if not sm:
                continue
            om = _SQLOP.search(block)
            fm = _FNDEF.search(text, bm.end() - 2)
            if not fm:
                continue
            out.setdefault(fm.group(1), (sm.group(1), om.group(1) if om else None))
    return out


_COLUMNS_META = Path(__file__).resolve().parent.parent / "meta" / "sql-columns.json"


def declared_columns(path=_COLUMNS_META):
    """The column facts stated in `meta/sql-columns.json`, keyed by the composite
    type a function returns, or by its SQL name when it returns `record`."""
    doc = json.loads(Path(path).read_text())
    return {key: entry["columns"] for key, entry in doc["rows"].items()}


def declared_composites(path=_COLUMNS_META):
    """The composite types of another extension a SQL function returns, stated in
    `meta/sql-columns.json` beside the rows #declared_columns reads, since the SQL the
    catalog reads creates none of them; {typeName: [(column, type), ...]} as
    #_composite_types yields the ones it creates: PostGIS's `geomval`, the rows of
    `dumpAsPolygons`."""
    doc = json.loads(Path(path).read_text())
    return {key: [tuple(c) for c in entry["columns"]] for key, entry in (doc.get("composites") or {}).items()}


def declared_arrays(path=_COLUMNS_META):
    """The layout a wrapper gives the SQL array a function returns beyond the C array,
    stated in `meta/sql-columns.json` beside the rows #declared_columns reads, keyed by
    SQL name: {sqlName: {"nulls": ..., "nullElement": ..., "rowLength": {"call": ...,
    "args": [...]}}}, each statement holding the keys its wrapper needs."""
    doc = json.loads(Path(path).read_text())
    return {key: {k: v for k, v in entry.items() if k != "note"} for key, entry in (doc.get("arrays") or {}).items()}


def attach_array_shapes(idl, declared=None):
    """(idl, number of signatures stating their array's layout) once each SQL signature
    returning an array whose layout only its wrapper gives states it as `arrayShape`:
    `nulls`, the output array whose true elements are NULL elements of the SQL array,
    `nullElement`, the C value an element holds where the SQL array holds NULL, and
    `rowLength`, the public function and the parameters of the function answering the
    length of each row of a two-dimensional SQL array, its rows laid out one after the
    other in the C array. `dumpValues(raster, integer, boolean)` answers the values of a
    band as a height by width array, NULL where `nodata` is true, each row `raster_width`
    of the raster long, as #declared_columns states what a wrapper computes of a row.
    `clusterDBSCAN(geometry[], float, integer)` answers NULL for a noise point, for which
    `geo_cluster_dbscan` writes the greatest `uint32_t`.

    A statement naming no output array of its function, a call the catalog does not
    hold or parameters the function does not take, or a statement no signature takes,
    stops the catalog: a binding reading it would lay out an array PostgreSQL does not
    return."""
    declared = declared_arrays() if declared is None else declared
    names = {f["name"] for f in idl["functions"]}
    bad, used, n = [], set(), 0
    for f in idl["functions"]:
        outs = {a["param"] for a in (f.get("shape") or {}).get("outputArrays") or ()}
        params = {p["name"] for p in f.get("params") or ()}
        for s in f.get("sqlSignatures") or ():
            key = s.get("sqlName") or f.get("sqlfn")
            st = declared.get(key)
            if not st or not str(s.get("ret") or "").endswith("[]"):
                continue
            used.add(key)
            rl = st.get("rowLength")
            if ("nulls" in st and st["nulls"] not in outs) or (
                rl and (rl["call"] not in names or not set(rl["args"]) <= params)
            ):
                bad.append(f"{f['name']}: {key}({', '.join(s['args'])})")
                continue
            s["arrayShape"] = dict(st)
            n += 1
    bad += [f"{key}: no SQL signature returning an array" for key in declared if key not in used]
    if bad:
        raise ValueError(
            "SQL array layouts meta/sql-columns.json states that no function takes:\n  " + "\n  ".join(sorted(set(bad)))
        )
    return idl, n


def declared_inputs(path=_COLUMNS_META):
    """The C parameters a wrapper fills from a two-dimensional SQL array it takes, stated in
    `meta/sql-columns.json` beside the layouts #declared_arrays reads, keyed by SQL name and
    then by the position of the argument: {sqlName: {position: {"values": ..., "rows": ...,
    "columns": ..., ...}}}."""
    doc = json.loads(Path(path).read_text())
    return {
        key: {int(k): dict(v) for k, v in entry["args"].items()} for key, entry in (doc.get("inputs") or {}).items()
    }


def _restate_input_arrays(func, stated):
    """Give the C arrays the layout `stated` names the length it states in
    `shape.inputArrays` of `func`. #_input_arrays of parser/shapeinfer.py counts a run of
    arrays by the integer that follows it, which a block of rows and columns does not
    follow: raster_set_values takes `values`, `nodata` and `noset` before `nosetwidth`,
    `nosetheight` and `count`, so the run reads all three as `nosetwidth` long. An array
    whose layout states its `count` is that long, its `nulls` as long as its `values`; an
    array whose layout states only its rows and columns is as long as their product, which
    no one parameter is, so it leaves `shape.inputArrays`, its layout stated in
    `inputShape` alone."""
    lengths = {}
    for layout in stated.values():
        for key in ("values", "nulls"):
            if key in layout:
                lengths[layout[key]] = layout.get("count")
    shape = func.get("shape") or {}
    arrays = []
    for a in shape.get("inputArrays") or ():
        if a["param"] not in lengths:
            arrays.append(a)
        elif lengths[a["param"]]:
            arrays.append(dict(a, lengthFrom={"kind": "param", "name": lengths[a["param"]]}))
    if arrays:
        shape["inputArrays"] = arrays
    elif "inputArrays" in shape:
        del shape["inputArrays"]


def attach_input_shapes(idl, declared=None):
    """(idl, number of signatures stating the layout of an array they take) once each SQL
    signature taking a two-dimensional array whose layout only its wrapper reads states it
    as `inputShape`, as #attach_array_shapes states the layout of an array a signature
    returns: for the position of each such argument, `values`, the C array of its elements
    row by row, `rows` and `columns`, the parameters of its size, `count`, the parameter of
    its number of elements, `nulls`, the C array true for its NULL elements, or
    `nullElement`, the value a NULL element passes where none is stated.
    `setValues(raster, integer, integer, integer, float[], boolean[], boolean)` passes its
    values as `values`, `nodata`, `height`, `width` and `count` of raster_set_values, and
    its flags as `noset`, `nosetheight` and `nosetwidth`, a NULL flag false.

    A statement naming a parameter the function does not take, an argument that is no
    array, or a statement no signature takes, stops the catalog: a binding reading it would
    pass the function arguments PostgreSQL does not."""
    declared = declared_inputs() if declared is None else declared
    bad, used, n = [], set(), 0
    for f in idl["functions"]:
        params = {p["name"] for p in f.get("params") or ()}
        for s in f.get("sqlSignatures") or ():
            key = s.get("sqlName") or f.get("sqlfn")
            st = declared.get(key)
            if not st:
                continue
            used.add(key)
            args = list(s.get("args") or ())
            named = {v for a in st.values() for k, v in a.items() if k != "nullElement"}
            if not named <= params or any(k >= len(args) or not args[k].endswith("[]") for k in st):
                bad.append(f"{f['name']}: {key}({', '.join(args)})")
                continue
            s["inputShape"] = {str(k): dict(v) for k, v in sorted(st.items())}
            _restate_input_arrays(f, st)
            n += 1
    bad += [f"{key}: no SQL signature taking an array" for key in declared if key not in used]
    if bad:
        raise ValueError(
            "SQL array inputs meta/sql-columns.json states that no function takes:\n  " + "\n  ".join(sorted(set(bad)))
        )
    return idl, n


# The SQL type of a by-value C parameter of a signature #attach_declared_signatures derives:
# a MEOS base type of #C_BASE_TYPES in PostgreSQL's spelling (#SQL_ALIASES), `uint32`
# read as `integer`, as the 19 SQL signatures of a `uint32` parameter read it (PostgreSQL
# has no unsigned type), and a C string as `text`. A type with two SQL types (GSERIALIZED is
# a geometry or a geography) has none here, so a function taking it states no signature.
_DECLARED_SQL = {
    **{c: SQL_ALIASES.get(m, m) for c, m in C_BASE_TYPES.items() if isinstance(m, str)},
    "uint32": "integer",
    "char": "text",
}


def _declared_arg(param, arrays, structs):
    """(SQL type, input layout) of `param` of a function no SQL signature states, as
    #attach_declared_signatures reads it, or None when its C type has no one SQL type."""
    base, stars = _c_base(param["canonical"])
    if param["name"] in arrays:
        struct = structs.get(base)
        if (
            stars != 1
            or not struct
            or not struct.get("fields")
            or not all(fl.get("sqlName") for fl in struct["fields"])
        ):
            return None
        return f"{base}[]", {"values": param["name"], "count": arrays[param["name"]]}
    if base == "char" and stars == 1:
        return "text", None
    if stars:
        return None
    return (_DECLARED_SQL[base], None) if base in _DECLARED_SQL else None


def attach_declared_signatures(idl):
    """(idl, number of signatures derived) once each public function whose `@sqlfn` names a
    SQL function MobilityDB does not create states the signature its C declaration gives,
    marked `fromDeclaration`. MobilityDB registers a point cloud schema by inserting its
    rows, so pointCloudSchemaRegister, the `@sqlfn` of meos_pc_schema_register_dims, has no
    SQL signature to read; its parameters are `integer`, `integer`, `text` and the rows of
    its dimensions.

    A by-value parameter takes the SQL type #_DECLARED_SQL gives its C type. An array of
    `shape.inputArrays` whose element is a structure each field of which states its
    `sqlName` is one argument, an array of that structure, its layout stated as
    `inputShape`, as #attach_input_shapes states it: `values` the C array, `count` the
    parameter of its length, which is no argument of its own. A function with an out
    parameter, or a parameter or return of no one SQL type, states none."""
    structs = {s["name"]: s for s in idl.get("structs") or ()}
    n = 0
    for f in idl["functions"]:
        if f.get("api") != "public" or not f.get("sqlfn") or f.get("sqlSignatures"):
            continue
        shape = f.get("shape") or {}
        if shape.get("outParams"):
            continue
        arrays = {
            a["param"]: a["lengthFrom"]["name"]
            for a in shape.get("inputArrays") or ()
            if (a.get("lengthFrom") or {}).get("kind") == "param"
        }
        counts = set(arrays.values())
        ret = _c_base(f["returnType"]["canonical"])
        ret_sql = "void" if ret == ("void", 0) else (_DECLARED_SQL.get(ret[0]) if not ret[1] else None)
        args, layout = [], {}
        for p in f.get("params") or ():
            if p["name"] in counts:
                continue
            typed = _declared_arg(p, arrays, structs)
            if typed is None:
                break
            if typed[1]:
                layout[str(len(args))] = typed[1]
            args.append(typed[0])
        else:
            if ret_sql is None:
                continue
            sig = {"args": args, "ret": ret_sql, "fromDeclaration": True}
            if layout:
                sig["inputShape"] = layout
            f["sqlSignatures"] = [sig]
            n += 1
    return idl, n


def _c_base(ctype):
    """A C type without `const`, `struct` and its pointer levels, with the
    `<stdint.h>` spellings read as MEOS's own (`int64_t` is `int64`), and the number of
    pointer levels: `const Temporal **` is (`Temporal`, 2)."""
    t = re.sub(r"\b(?:const|struct)\b", "", ctype or "")
    stars = t.count("*")
    t = " ".join(t.replace("*", " ").split())
    return re.sub(r"^(u?int(?:8|16|32|64))_t$", r"\1", t), stars


# The cell ids MEOS declares by their own name, `typedef uint64 H3Index` and alike,
# which #_TYPE_MAP of parser/typerecover.py spells `uint64_t` catalog-wide, beside the
# SQL type each one is.
_CELL_IDS = {"H3Index": "h3index", "Quadbin": "quadbin", "S2CellId": "s2cell"}


def _sql_ctypes(idl):
    """SQL type name -> the C types a value of it can arrive as, read from the
    catalog: a class is its `cType` (the object model names `TInt`, `TsTzSpanSet`,
    `Geometry` after the SQL types, lower-cased), every temporal type a `Temporal`,
    a base type its C spelling (#C_BASE_TYPES of parser/typescope.py, in
    PostgreSQL's spelling through #sql_spellings), a cell id `uint64`, every
    base type of the type relations also a `Datum`, and every set, span and span set
    the type relations build over a base type the `cType` of the class `Set`, `Span`
    or `SpanSet` (`h3indexset` is a `Set`)."""
    out = {}
    for cls, rec in ((idl.get("objectModel") or {}).get("classes") or {}).items():
        if rec.get("cType"):
            out.setdefault(cls.lower(), set()).add(_c_base(rec["cType"])[0])
    for temptype in idl.get("temporalTypes") or {}:
        out.setdefault(temptype, set()).add("Temporal")
    for sqltype in _CELL_IDS.values():
        out.setdefault(sqltype, set()).add("uint64")
    for c, meos in C_BASE_TYPES.items():
        for m in meos if isinstance(meos, tuple) else (meos,):
            for name in sql_spellings({m}):
                out.setdefault(name, set()).add(c)
    classes = (idl.get("objectModel") or {}).get("classes") or {}
    containers = {"set": "Set", "span": "Span", "spanset": "SpanSet"}
    for base, rel in ((idl.get("typeRelations") or {}).get("byBase") or {}).items():
        for name in sql_spellings({base}):
            out.setdefault(name, set()).add("Datum")
        for kind, cls in containers.items():
            ctype = (classes.get(cls) or {}).get("cType")
            if rel.get(kind) and ctype:
                out.setdefault(rel[kind], set()).add(_c_base(ctype)[0])
    # PostgreSQL's own name of float8, which the SQL of MobilityDB states beside `float`
    if "float" in out:
        out["double precision"] = out["float"]
    return out


def _row_slots(func, retset, width, struct, classes):
    """The C values that can feed the columns of one row of `func`, in the order a
    row lists them: each is (source, C type, pointer levels) where `source` is the
    column's `from` and, inside one C value, its `element` or `field`.

    A set of rows reads one element of each array per row: the returned array
    (split into `groupSize` elements per row when it is flattened, into the fields
    of its struct when it is an array of structs) and each out-parameter array.
    One row reads the returned value, each element of a returned fixed array (a
    quaternion), and each out-parameter, an array out-parameter whole; a `bool`
    returned beside out-parameters says whether there is a row, and feeds none.
    The count of an array feeds no column, and a struct a class stands for (a
    `TBox` tile) is one value, not its fields.

    The integers of a group with one element per input array are the indices of an
    element of each (`eContainsPairs`): C counts them from 0 and SQL from 1, which
    `"offset": 1` adds."""
    shape = func.get("shape") or {}
    ar = shape.get("arrayReturn")
    params = [(p["name"], p.get("cType")) for p in func.get("params") or ()]
    length = _out_count_param(func)
    outs = set(shape.get("outParams") or ())
    outarrays = {a["param"] for a in shape.get("outputArrays") or ()}
    slots = []
    if ar:
        elem, stars = _c_base(ar["element"]["c"])
        if ar.get("groupSize"):
            indices = elem == "int" and not stars and ar["groupSize"] == len(shape.get("inputArrays") or ())
            at = {"offset": 1} if indices else {}
            slots += [({"from": "return", "element": k, **at}, elem, stars) for k in range(ar["groupSize"])]
        elif struct and not stars and elem not in classes:
            slots += [({"from": "return", "field": f["name"]}, *_c_base(f["cType"])) for f in struct["fields"]]
        elif not retset and not outarrays:
            slots += [({"from": "return", "element": k}, elem, stars) for k in range(width)]
        else:
            slots.append(({"from": "return"}, elem, stars))
    else:
        ret, stars = _c_base((func.get("returnType") or {}).get("c"))
        if ret not in ("void", "bool") or not outs:
            slots.append(({"from": "return"}, ret, stars))
    for name, ctype in params:
        if name in outs and name != length:
            base, stars = _c_base(ctype)
            # An out-parameter points at what it returns: one pointer level less. A
            # set of rows reads one element of an array out-parameter per row.
            stars -= 1 + (retset and name in outarrays)
            slots.append(({"from": name}, base, stars))
    return slots


def _fits(sqltype, cbase, stars, sqlc):
    """Whether a C value of base type `cbase` behind `stars` pointer levels can be a
    value of SQL type `sqltype`: a `Datum` or a by-value base type bare (`int`,
    `TimestampTz`), a struct bare (a `TBox` array element) or behind one pointer
    (`Temporal *`, `SpanSet *`), an SQL array a C array of its elements."""
    if sqltype.endswith("[]"):
        return stars >= 1 and _fits(sqltype[:-2], cbase, stars - 1, sqlc)
    if cbase not in sqlc.get(sqltype, ()):
        return False
    return stars == 0 if cbase == "Datum" else stars <= 1


def _column_sources(func, sig, sqlc, declared, struct):
    """The columns of the row `sig` returns, each naming the C value feeding it by
    `from`: `return`, the value or array the function returns, or an out-parameter,
    and `element` or `field` inside it. Each column is fed by the first C value of
    its type not already feeding one, so the SQL column order and the C parameter
    order need not agree: `valueTimeSplit` rows `(number, time, tnumber)` read the
    out-parameters `value_bins`, `time_bins` and the returned fragments,
    `tDisjointPairs` rows `(i, j, periods)` the two elements of the returned index
    pair and the out-parameter `periods`. None when a column fits no C value, when
    it fits values of two C sources, or when a C value feeds no column.

    `meta/sql-columns.json` states what only the wrapper does: a column numbering
    the rows from 1, as PostgreSQL's WITH ORDINALITY (`"from": "ordinal"`, the index
    of a tile). It also states the C value feeding a column
    where two C values of the column's type fit it (`"from": "return"` or the name
    of an out-parameter, the key and the value of `jsonbEachText`); the column
    takes that value, and a statement naming no C value of the function stops the
    catalog as a column nothing feeds does. A statement naming the `field` of a
    returned struct feeds its column from that field, and a row naming fields reads
    those only: the rows of `valueCount` read the `value` and `count` of a
    `ValueCount`, the rows of `valuePercent` its `value` and `percent`."""
    stated = declared.get(sig["ret"]) or declared.get(sig.get("sqlName") or func.get("sqlfn")) or {}
    cols = sig["columns"]
    fed = [c for c in cols if stated.get(c["name"], {}).get("from") != "ordinal"]
    classes = {c for cs in sqlc.values() for c in cs}
    slots = _row_slots(func, sig.get("retSet", False), len(fed), struct, classes)
    fields = {s["field"] for s in stated.values() if "field" in s}
    if fields:
        slots = [x for x in slots if x[0].get("field") in fields | {None}]
    used, out = set(), {}
    # A column stated with the C value feeding it takes that value: two C values of
    # one type leave the source of their columns to the statement, never to order.
    for c in fed:
        src = stated.get(c["name"], {}).get("from")
        field = stated.get(c["name"], {}).get("field")
        if src is None and field is None:
            continue
        named = [
            k
            for k, (slot, _, _) in enumerate(slots)
            if src in (None, slot["from"]) and field in (None, slot.get("field")) and k not in used
        ]
        if len(named) != 1:
            return None
        used.add(named[0])
        out[c["name"]] = dict(slots[named[0]][0])
    for c in fed:
        if c["name"] in out:
            continue
        fits = [k for k, (_, base, stars) in enumerate(slots) if k not in used and _fits(c["type"], base, stars, sqlc)]
        if not fits or len({slots[k][0]["from"] for k in fits}) > 1:
            return None
        used.add(fits[0])
        out[c["name"]] = dict(slots[fits[0]][0])
    if len(used) != len(slots):
        return None
    result = []
    for c in cols:
        entry = {"name": c["name"], "type": c["type"]}
        entry.update(out.get(c["name"], {}))
        entry.update(stated.get(c["name"], {}))
        result.append(entry)
    return result


def declared_loops(path=_COLUMNS_META):
    """The elements a wrapper looping over a SQL array reads for a NULL array, stated in
    `meta/sql-columns.json` beside the layouts #declared_arrays reads, keyed by SQL name:
    {sqlName: {"call": ..., "args": [...]}}."""
    doc = json.loads(Path(path).read_text())
    return {key: dict(entry["absent"]) for key, entry in (doc.get("loops") or {}).items()}


def _loop_composition(func, sig, sqlc, layouts, loops, names):
    """The composition a signature #_loops_over_an_array states, or None when a column of
    its rows has no source: `func` called once per element of the array, each call answering
    one row. `dumpValues(raster, integer[], boolean)` is

        {"operands": [{"arg": 0, "param": "rast"},
                      {"each": 1, "param": "band",
                       "absent": {"call": "raster_num_bands", "args": ["rast"]}},
                      {"arg": 2, "param": "exclude_nodata"}],
         "columns": [{"name": "nband", "type": "integer", "from": "each"},
                     {"name": "valarray", "type": "double precision[]", "from": "return",
                      "arrayShape": {...}}],
         "call": "raster_dump_values"}

    where `each` is the argument whose elements the calls read in order and `absent` the
    public function answering the number n of calls for a NULL array, whose elements are
    then 1 to n. A row holds the element, in the one column of its type, and the array the
    call answers, laid out as #attach_array_shapes states it for the signature of one
    element. An array with a default of NULL needs its `absent` statement."""
    inputs, types = _signature_inputs(func, sig)
    at = [
        k
        for k, (t, p) in enumerate(zip(types, inputs, strict=False))
        if t.endswith("[]") and not _fits(t, *_c_base(p.get("cType")), sqlc)
    ]
    name = sig.get("sqlName") or func.get("sqlfn")
    layout, absent = layouts.get(name) or {}, loops.get(name)
    shape = func.get("shape") or {}
    defaults = list(sig.get("argDefaults") or [None] * len(types))
    if len(at) != 1 or not shape.get("arrayReturn"):
        return None
    k = at[0]
    element = [c for c in sig["columns"] if SQL_ALIASES.get(c["type"], c["type"]) == types[k][:-2]]
    answer = [c for c in sig["columns"] if c not in element]
    if len(element) != 1 or len(answer) != 1 or not answer[0]["type"].endswith("[]"):
        return None
    elem, stars = _c_base(shape["arrayReturn"]["element"]["c"])
    if not _fits(answer[0]["type"], elem, stars + 1, sqlc):
        return None
    # An array the call fills beside the one it answers flags its NULL elements
    if {a["param"] for a in shape.get("outputArrays") or ()} - {layout.get("nulls")}:
        return None
    if str(defaults[k]).upper() == "NULL" and absent is None:
        return None
    if absent and (absent["call"] not in names or not set(absent["args"]) <= {p["name"] for p in inputs}):
        return None
    operands = [{"arg": i, "param": p["name"]} for i, p in enumerate(inputs)]
    operands[k] = {"each": k, "param": inputs[k]["name"], **({"absent": absent} if absent else {})}
    source = {
        element[0]["name"]: {"from": "each"},
        answer[0]["name"]: {"from": "return", **({"arrayShape": dict(layout)} if layout else {})},
    }
    return {
        "sqlName": name,
        "args": list(sig["args"]),
        "required": sum(1 for d in defaults if d is None),
        "argDefaults": defaults,
        "ret": sig["ret"],
        "retSet": True,
        "columns": [{"name": c["name"], "type": c["type"], **source[c["name"]]} for c in sig["columns"]],
        "operands": operands,
        "call": func["name"],
    }


def attach_row_sources(idl, declared=None, layouts=None, loops=None):
    """Name the C value feeding each column of every row a SQL signature returns.

    Runs once the object model and the type relations are attached, since a column
    is matched to a C value by type. A row whose columns no C value and no
    declaration feeds stops the catalog: guessing a column's source would hand a
    binding a row PostgreSQL does not return. Such a row of a signature passing a SQL
    array where the function takes one element of it (#_loops_over_an_array) is the
    wrapper's loop of calls, not a projection of the function: it moves to the top-level
    `compositions`, as #attach_wrapper_compositions moves the signature of a wrapper casting
    an argument, with the operand the calls loop over (#_loop_composition).
    `dumpValues(raster, integer[], boolean)` calls `raster_dump_values` once per band of
    its array, and each row's `nband` is a band of the argument. A statement of
    `meta/sql-columns.json` on a loop no signature takes stops the catalog."""
    # The statements of the file are held to the SQL signatures, once there are any
    checked = declared is None and any(f.get("sqlSignatures") for f in idl["functions"])
    declared = declared_columns() if declared is None else declared
    layouts = declared_arrays() if layouts is None else layouts
    loops = declared_loops() if loops is None else loops
    names = {f["name"] for f in idl["functions"] if f.get("api") in (None, "public")}
    composed = []
    sqlc = _sql_ctypes(idl)
    structs = {s["name"]: s for s in idl.get("structs") or ()}
    unfed, n = [], 0
    for f in idl["functions"]:
        ar = (f.get("shape") or {}).get("arrayReturn")
        struct = structs.get(_c_base(ar["element"]["c"])[0]) if ar else None
        unfit = []
        for s in f.get("sqlSignatures") or ():
            if not s.get("columns"):
                continue
            columns = _column_sources(f, s, sqlc, declared, struct)
            loop = None
            if columns is None and s.get("retSet") and _loops_over_an_array(f, s, sqlc):
                loop = _loop_composition(f, s, sqlc, layouts, loops, names)
            if loop is not None:
                unfit.append(s)
                composed.append(loop)
            elif columns is None:
                unfed.append(
                    f"{f['name']}: {s.get('sqlName', f.get('sqlfn'))}({', '.join(s['args'])}) RETURNS {s['ret']}"
                )
            else:
                s["columns"] = columns
                n += 1
        if unfit:
            f["sqlSignatures"] = [s for s in f["sqlSignatures"] if s not in unfit]
    if unfed:
        raise ValueError(
            "SQL rows with a column MEOS states no source for; state it in "
            "meta/sql-columns.json:\n  " + "\n  ".join(sorted(set(unfed)))
        )
    unused = set(loops) - {c["sqlName"] for c in composed}
    if checked and unused:
        raise ValueError(
            "loops meta/sql-columns.json states that no SQL signature takes:\n  " + "\n  ".join(sorted(unused))
        )
    if composed:
        idl.setdefault("compositions", []).extend(composed)
    return idl, n


def _signature_fits(func, sig, sqlc):
    """Whether the arguments of `sig` fit the C input parameters of `func`, in their order
    or in the one other order a wrapper may pass them in, as #_Resolver.params of
    parser/compositions.py matches the operands of a call: True or False, or None when the
    two counts differ (an argument left to its default). The parameters `sig` binds, the
    out-parameters and the length of each input array take no argument: a SQL array is
    the C array together with its count (`shape.inputArrays`)."""
    got = _signature_inputs(func, sig)
    if got is None:
        return None
    inputs, types = got

    def fit(order):
        return all(_fits(t, *_c_base(p.get("cType")), sqlc) for t, p in zip(types, order, strict=False))

    return fit(inputs) or any(fit(o) for o in permutations(inputs))


def _signature_inputs(func, sig):
    """(the C input parameters of `func`, the SQL types of the arguments of `sig`) as
    #_signature_fits matches them, or None when the two counts differ."""
    shape = func.get("shape") or {}
    bound = sig.get("boundArgs") or shape.get("boundArgs") or {}
    out = set(shape.get("outParams") or ())
    out |= {
        (a.get("lengthFrom") or {}).get("name")
        for a in shape.get("inputArrays") or ()
        if (a.get("lengthFrom") or {}).get("kind") == "param"
    }
    inputs = [p for p in func.get("params") or () if p["name"] not in out and p["name"] not in bound]
    if len(inputs) != len(sig["args"]):
        return None
    types = []
    for a in sig["args"]:
        t = re.sub(r"\s*\(.*\)$", "", a.strip().lower())
        types.append(SQL_ALIASES.get(t, t))
    return inputs, types


def _loops_over_an_array(func, sig, sqlc):
    """Whether `sig` passes a SQL array where `func` takes one element of it, an argument
    `X[]` at a C parameter of the type of an `X` (#_signature_inputs): the wrapper calls
    the function once per element, as `dumpValues(raster, integer[], boolean)` calls
    `raster_dump_values` once per band."""
    got = _signature_inputs(func, sig)
    if got is None:
        return False
    inputs, types = got
    return any(
        t.endswith("[]")
        and _fits(t[:-2], *_c_base(p.get("cType")), sqlc)
        and not _fits(t, *_c_base(p.get("cType")), sqlc)
        for t, p in zip(types, inputs, strict=False)
    )


def attach_claims_fit(idl):
    """(idl, number of signatures given up) once every claimant of a shared SQL signature
    keeps it only if its C parameters fit it.

    Two public functions can claim one SQL signature: a wrapper serving a whole family
    (`Tbox_value_tiles`) is claimed by each typed MEOS function behind it
    (`tintbox_value_tiles`, `tbigintbox_value_tiles`, `tfloatbox_value_tiles`), and a type
    scope naming the box all three take keeps every signature on each. A binding then
    calls whichever claimant it meets first, and `valueTiles(tbox, integer, integer,
    boolean)` reaches the `int64` kernel. Where another claimant's parameters fit the
    signature (#_signature_fits), a claimant whose parameters do not gives it up; a
    signature no claimant or every claimant fits stays where it is. Runs once the object
    model and the type relations are attached, as #attach_row_sources does, since a
    parameter is matched to a SQL type by its C type."""
    sqlc = _sql_ctypes(idl)
    claims = {}
    for f in idl["functions"]:
        if f.get("api") != "public":
            continue
        for s in f.get("sqlSignatures") or ():
            key = (s.get("sqlName") or f.get("sqlfn"), tuple(s["args"]))
            claims.setdefault(key, []).append((f, s))
    n = 0
    for pairs in claims.values():
        if len(pairs) < 2:
            continue
        fits = [(f, s, _signature_fits(f, s, sqlc)) for f, s in pairs]
        if not any(v is True for _, _, v in fits):
            continue
        for f, s, v in fits:
            if v is False:
                f["sqlSignatures"] = [x for x in f["sqlSignatures"] if x is not s]
                n += 1
    # A function may keep only signatures carrying another name than its sqlfn
    idl, _ = state_deployed_sqlfn(idl)
    return idl, n


def attach_sqlfn_map(idl, meos_src, mdb_src, sql_src=None):
    m2d = _meos_to_mdb(meos_src)
    d2s = _mdb_to_sql(mdb_src)
    w2sig = _wrapper_sql_sigs(sql_src) if sql_src else {}
    direct = _meos_direct_sql(meos_src)
    n = 0
    # One wrapper commonly backs a whole per-type family — `Set_values` is the body
    # behind getValues(intset), getValues(cbufferset) and fourteen more — so a
    # wrapper's signature list is the union over its claimants, not the surface of
    # any one of them. Each function therefore keeps only the signatures its own
    # TYPE SCOPE covers; scopes MEOS does not state are declared in
    # meta/type-scope.json, and an underivable claimant fails generation rather
    # than silently taking the union or nothing.
    scope_facts = scope_bodies = scope_params = None
    declared = {}
    shared_wrappers = set()
    if w2sig:
        meos_root = Path(meos_src).parent
        scope_facts = TypeFacts(meos_root)
        scope_bodies, scope_params = read_bodies(meos_root)
        declared = declared_scopes()
        claimed = {}
        for f in idl["functions"]:
            if f.get("api") != "public":
                continue
            # EVERY wrapper the function claims, not just the first: a wrapper is
            # shared whenever two functions name it, in whatever position. Reading
            # only the first left a wrapper claimed second by everyone (Numset_scale,
            # named after Numset_shift by all five numeric set types) out of
            # `shared_wrappers`, so its signatures went unfiltered.
            for w in m2d.get(f["name"]) or ():
                claimed.setdefault(w, []).append(f["name"])
        shared_wrappers = {w for w, names in claimed.items() if len(names) > 1 and len(w2sig.get(w) or ()) > 1}
        require_scopes(
            [n for w in shared_wrappers for n in claimed[w]], scope_facts, scope_bodies, scope_params, declared
        )
    # Transient map: MEOS function name -> every SQL name it resolves to, for the
    # functions that fan out (a shared wrapper / ever-always pair). This is NOT
    # catalog output — every binding reads only the primary `sqlfn` — it is working
    # data handed to the case-collision lint, which must see every spelling.
    multi = {}
    for f in idl["functions"]:
        wrappers = m2d.get(f["name"])
        # A MEOS function can back several wrappers (the ever/always pair), each
        # carrying its own @sqlfn; collect the (sqlfn, sqlop) pairs across all of
        # them in order, keeping the primary (first) wrapper for back-compat.
        pairs = []
        for w in wrappers or []:
            for entry in d2s.get(w, []):
                if entry not in pairs:
                    pairs.append(entry)
        if not pairs:
            # Fill-only fallback: a direct @sqlfn / @sqlop on the MEOS function
            # itself (no PG wrapper — the PG registration is deferred to a host
            # extension). Never reached when the wrapper chain resolves.
            dsql = direct.get(f["name"])
            if not dsql:
                continue
            sqlfn, sqlop = dsql
            if sqlfn:
                f["sqlfn"] = sqlfn
            if sqlop:
                f["sqlop"] = sqlop
            n += 1
            continue
        f["mdbC"] = wrappers[0]
        f["sqlfn"] = pairs[0][0]
        # The SQL-facing arity (required..total). Lets a generator expose the SQL
        # signature instead of the wider C one: args beyond sqlArity are SQL-optional
        # (DEFAULT), and C params beyond sqlArityMax are C-only out-params.
        # The registration surface is the union over EVERY wrapper the function
        # claims, not the first one's alone. One MEOS function commonly backs a
        # whole SET of wrappers — the ever/always pair (eDwithin + aDwithin over
        # one `ea_dwithin_*`), the shift/scale/shiftScale trio over one
        # `*_shift_scale`, send + asBinary over one `*_as_wkb` — and each wrapper
        # registers its OWN CREATE FUNCTION overloads. Keeping only `wrappers[0]`
        # dropped every sibling wrapper's overloads, so half of each ever/always
        # pair and two thirds of each shift/scale trio were invisible to bindings.
        # It is also what made a COMMUTED wrapper unrepresentable: `NAD_stbox_tgeo`
        # is a second wrapper over the one `nad_tgeo_stbox`, so even a correct
        # `@csqlfn #NAD_tgeo_stbox() #NAD_stbox_tgeo()` could not have carried the
        # argument-swapped overload through.
        # Each wrapper is scope-filtered on its own — a scope answers "which types
        # does this function serve", which is per wrapper — and the union is
        # de-duplicated, since two wrappers may legitimately register the same
        # overload under the same name.
        scoped = False
        sigs, seen = [], set()
        for w in wrappers:
            wsigs = w2sig.get(w)
            if not wsigs:
                continue
            # Only a public claimant of a shared wrapper is filtered: those are the
            # functions a binding projects, and the ones require_scopes has proven a
            # scope for. An internal function is not part of any binding surface.
            if w in shared_wrappers and f.get("api") == "public":
                kept, signal = scoped_signatures(f["name"], wsigs, scope_facts, scope_bodies, scope_params, declared)
                if signal != "none":
                    wsigs = kept
                    scoped = True
            for s in wsigs:
                key = (s["sqlName"], tuple(s["args"]), s["ret"], s["retSet"])
                if key not in seen:
                    seen.add(key)
                    sigs.append(s)
        if sigs:
            f["sqlArity"] = min(s["required"] for s in sigs)
            f["sqlArityMax"] = max(len(s["args"]) for s in sigs)
            # The binding-facing SQL return type (the CREATE FUNCTION `RETURNS` clause).
            # Lets a generator render the concrete SQL subtype for a polymorphic
            # `Temporal *` C return (getX -> tfloat, centroid -> tgeompoint). One wrapper
            # normally has a single return type; record all if overloads disagree.
            rets = {s["ret"] for s in sigs if s["ret"]}
            if len(rets) == 1:
                f["sqlReturnType"] = next(iter(rets))
            elif len(rets) > 1:
                f["sqlReturnTypeAll"] = sorted(rets)
            # The EXACT per-overload SQL signatures — the mechanical registration surface.
            # A binding emits one registration per entry over the concrete arg types, with
            # NO type-scope heuristic (minInstant lands on exactly its {tint,tbigint,tfloat,
            # ttext} overloads), under the entry's own SQL name.
            # One C wrapper very commonly backs a per-type NAME FAMILY: Temporal_to_tinstant
            # is exposed as tintInst/tbigintInst/.../ttextInst — one CREATE FUNCTION per base
            # type, all resolving to the one wrapper — and likewise the constructor, I/O
            # (From{Binary,HexWKB,MFJSON}, _in/_out/_recv/_send) and transform families. The
            # single @sqlfn doxygen tag names only ONE representative, so keep EVERY overload
            # and stamp it with `sqlName` when the wrapper backs more than one distinct name;
            # a binding registers each `<T>Inst`/`<T>Seq`/... by its own name rather than
            # hand-writing the non-representative types. Single-name wrappers stay {args,ret}
            # unchanged (their name is the function's `sqlfn`), so the common case is a no-op.
            # `argDefaults` (the per-arg literal SQL default, None for a required arg) is
            # attached ONLY for a signature that actually has an optional arg, so a binding
            # can render the shorter overload of a SQL-optional argument with its omitted
            # value; default-free signatures stay {args, ret} unchanged.
            # Scope filtering already reduced `sigs` to the overloads this function
            # serves, and a per-type function's own overload carries its OWN SQL name
            # (`bigintset_in`), not the representative the @sqlfn tag names
            # (`intset_in`). Dropping a name that differs from `sqlfn` would discard
            # exactly the signature the filter just proved belongs here, so a filtered
            # function keeps all of them and stamps the name whenever it differs.
            fam_names = {s["sqlName"] for s in sigs}
            multiname = len(fam_names) > 1 or (scoped and fam_names != {f["sqlfn"]})
            # The CREATE FUNCTION statements are what the extension deploys, so when
            # an unshared wrapper's signatures all carry ONE SQL name, that name is
            # this function's SQL surface whatever its tag spells. A tag names the
            # family rather than the function for the five topological bounding-box
            # backings — `@sqlfn contains_bbox` over a wrapper the extension exposes
            # as `contains`, the suffix separating `contains` from `contains_rid` in
            # the tag namespace — and trails the surface for a name still awaiting a
            # rename. Comparing against the tag alone drops every signature in both
            # cases, leaving the arity of a surface the catalog then cannot state.
            surface = f["sqlfn"]
            if surface not in fam_names and len(fam_names) == 1:
                surface = next(iter(fam_names))
            own = []
            for s in sigs:
                if not multiname and s["sqlName"] != surface:
                    continue
                entry = {"args": s["args"], "ret": s["ret"]}
                if s["retSet"]:
                    entry["retSet"] = True
                if s["columns"]:
                    entry["columns"] = [{"name": c, "type": t} for c, t in s["columns"]]
                if any(d is not None for d in s["argDefaults"]):
                    entry["argDefaults"] = s["argDefaults"]
                if multiname or s["sqlName"] != f["sqlfn"]:
                    entry["sqlName"] = s["sqlName"]
                own.append(entry)
            if own:
                f["sqlSignatures"] = own
        if pairs[0][1]:
            f["sqlop"] = pairs[0][1]
        # A shared wrapper / ever-always pair exposes >1 SQL name for this one MEOS
        # function. That fan-out is transient lint input, not catalog output (every
        # binding reads only the primary `sqlfn`), so collect it here and never write
        # it to the catalog — the singular `sqlfn` is the one canonical name per entry.
        if len(pairs) > 1:
            multi[f["name"]] = [s for s, _ in pairs]
        n += 1
    return idl, n, multi


def attach_aggfn_map(idl, meos_src):
    """Attach `sqlAggRole` — the aggregate-ROLE name(s) each aggregate function
    implements, read faithfully from @csqlaggfn in meos/src. This gives an
    aggregate member its own catalog identity (setUnionTransition, spanUnionFinal)
    distinct from the identically named binary set/span union FUNCTION, and lets a
    binding reconstruct the standard PostgreSQL aggregate model (a <aggregate> with
    its Transition / Combine / Final members) instead of guessing from name
    suffixes. A member shared by two aggregates (spanset_union_finalfn) carries a
    list. Faithful reader: the name is recorded verbatim, no derivation.

    The ROLE is what this field holds — `setUnionTransition` is the transition
    member OF the `setUnion` aggregate. The aggregate itself is `sqlAgg`, named
    the way the SQL surface names one where a scalar shares its spelling
    (merge / mergeAgg, tMin / tMinAgg)."""
    a2n = _meos_agg_names(meos_src)
    n = 0
    for f in idl["functions"]:
        names = a2n.get(f["name"])
        if names:
            f["sqlAggRole"] = names
            n += 1
    return idl, n


def attach_rows_function(idl, meos_src):
    """Attach `rowsFunction`, the MEOS function that finds the rows of a function whose SQL
    function returns rows, read from @csqlrows in meos/src: an engine planning a query with
    constant arguments counts the rows with it. The named function takes the input arguments
    of the tagged one, in their order, and answers a set with one value per row, NULL when
    there is no row (doc/specs/meos-naming.md of MobilityDB, Section 5.2).

    Returns (idl, number attached, errors): a tag naming no public function, several, or one
    that does not take these arguments or answer a set is an error and attaches nothing."""
    byname = {f["name"]: f for f in idl["functions"]}
    n, errors = 0, []
    for name, refs in sorted(_meos_tag_names(meos_src, _CSQLROWS).items()):
        f, g = byname.get(name), byname.get(refs[0])
        if f is None:
            errors.append(f"{name}: @csqlrows sits on a function the catalog does not hold")
            continue
        if len(refs) > 1:
            errors.append(f"{name}: @csqlrows names {len(refs)} functions: {', '.join(refs)}")
            continue
        if g is None or g.get("api") != "public":
            errors.append(f"{name}: @csqlrows names {refs[0]}, which is no public function")
            continue
        outs = set((f.get("shape") or {}).get("outParams") or [])
        want = [p["canonical"] for p in f["params"] if p["name"] not in outs]
        if [p["canonical"] for p in g["params"]] != want:
            errors.append(f"{name}: {refs[0]} does not take the input arguments of {name}")
        elif g["returnType"]["canonical"] != "Set *":
            errors.append(f"{name}: {refs[0]} answers {g['returnType']['canonical']}, not a set")
        else:
            f["rowsFunction"] = refs[0]
            n += 1
    return idl, n, errors


def attach_sqlaggfn_map(idl, meos_src, mdb_src):
    """Attach `sqlAgg` — the SQL AGGREGATE(s) a function's PG wrapper serves,
    read from @sqlaggfn in mobilitydb/src over the same @csqlfn chain that
    resolves `sqlfn`.

    `Agg` is how the SQL surface itself names an aggregate where a scalar shares
    its spelling (merge / mergeAgg, tMin / tMinAgg), so it is the word for the
    field that holds one. This is the name a binding registers (`tCount`), and
    it is a different fact from both neighbours it sits beside:

      `sqlfn`       the CREATE FUNCTION the wrapper backs (`tcount_transfn`) —
                    the aggregate's transition member, which no user calls;
      `sqlAggRole`  the aggregate-ROLE name from MEOS's @csqlaggfn
                    (`setUnionTransition`), naming the member WITHIN its
                    aggregate rather than the aggregate.

    Keeping them apart is what lets a binding tell an aggregate from a function
    without reading the C symbol's suffix, and it is why `sqlfn` can state the
    function it actually backs. Faithful reader: recorded verbatim, no
    derivation, and absent for every function whose wrapper carries no tag."""
    m2d = _meos_to_mdb(meos_src)
    d2a = _mdb_to_agg(mdb_src)
    n = 0
    for f in idl["functions"]:
        names = []
        for w in m2d.get(f["name"]) or ():
            for a in d2a.get(w) or ():
                if a not in names:
                    names.append(a)
        if names:
            f["sqlAgg"] = names
            n += 1
    return idl, n


# MEOS-C ever/always spatial-relationship functions are named <e|a><verb>_...; their
# @csqlfn must point at the matching <E|A><verb>_... wrapper. A copy-paste @csqlfn in
# meos/src (e.g. eintersects_tgeo_geo tagged #Aintersects_tgeo_geo) silently flips the
# resolved @sqlfn from eX to aX — which then drops the real overload from the eX dispatch
# group and lets a wrong subtype backing be reached (a runtime "must be of type ..." error
# in the bindings). The parser is faithful, so guard the SOURCE here: flag any function
# whose name e/a prefix disagrees with its resolved @sqlfn e/a prefix.
_EA_FAMILY = re.compile(
    r"^(e|a)(intersects|disjoint|contains|contained|covers|coveredby|touches|"
    r"dwithin|within|equals|crosses|overlaps)_"
)


def lint_ea_sqlfn(idl):
    """Return [(meos_c_name, sqlfn)] where the function's ever/always (e/a) name prefix
    contradicts its resolved @sqlfn — a source @csqlfn mistag in meos/src."""
    bad = []
    for f in idl["functions"]:
        sf = f.get("sqlfn")
        m = _EA_FAMILY.match(f["name"])
        if sf and m and re.match(r"^[ea][A-Z]", sf) and sf[0] != m.group(1):
            bad.append((f["name"], sf))
    return bad


# Relative-position MEOS-C functions are named <op>_...; their @csqlfn must point at
# the <Op>_... wrapper carrying the matching @sqlfn. The same class of copy-paste as
# lint_ea_sqlfn bites the time axis: a 1-D span reuses ONE value wrapper for both its
# value axis (left/right) and its time axis (before/after), so a time function tagged
# `@csqlfn #Left_span_value()` resolves to the value name `left` and the binding emits
# `left(tstzspan,...)` instead of `before(...)`. The function-name prefix is the SoT.
_POSITIONAL_OPS = {
    "left",
    "right",
    "overleft",
    "overright",
    "before",
    "after",
    "overbefore",
    "overafter",
    "below",
    "above",
    "overbelow",
    "overabove",
    "front",
    "back",
    "overfront",
    "overback",
}
_POSITIONAL_NAME = re.compile(r"^(" + "|".join(sorted(_POSITIONAL_OPS, key=len, reverse=True)) + r")_")


def lint_positional_sqlfn(idl):
    """Return [(meos_c_name, sqlfn)] where a relative-position function's name prefix
    (before_/left_/...) contradicts its resolved @sqlfn — a source @csqlfn mistag that
    mis-names one axis of a shared value/time position wrapper."""
    bad = []
    for f in idl["functions"]:
        sf = f.get("sqlfn")
        m = _POSITIONAL_NAME.match(f["name"])
        if sf and m and sf in _POSITIONAL_OPS and sf != m.group(1):
            bad.append((f["name"], sf))
    return bad


# A MEOS-C function's name ends in the container it takes — `_tstzset` a timestamptz
# set, `_tstzspanset` a span set — and its @csqlfn must name a wrapper over that same
# container. A copy-paste from the neighbouring block names the sibling container's
# wrapper instead, and nothing catches it: the wrapper exists, it is reachable, and its
# arity matches, so the catalog silently carries the SQL surface of the wrong overload
# (trgeometry_at_tstzset answering atTime(trgeometry, tstzspanset), leaving the
# timestamptz-set overload named by nothing).
# A CONCRETE function name over a GENERIC wrapper is the norm rather than a mistag —
# `adjacent_span_timestamptz` names `Adjacent_span_value` because one wrapper serves
# every base type — so both sides are read as a container FAMILY and only a
# disagreement between families is reported. That is what separates the seven real
# mistags from the forty names whose suffixes merely differ.
_CONTAINER_FAMILY = {
    "tstzspanset": "spanset",
    "tstzspan": "span",
    "tstzset": "set",
    "timestamptz": "value",
    "spanset": "spanset",
    "span": "span",
    "set": "set",
    "value": "value",
}
_CONTAINER_SUFFIX = tuple(sorted(_CONTAINER_FAMILY, key=len, reverse=True))


def _container_family(name):
    """The container family the name ends in, or None when it names no container."""
    low = name.lower()
    for suf in _CONTAINER_SUFFIX:
        if low.endswith("_" + suf):
            return _CONTAINER_FAMILY[suf]
    return None


def lint_container_family_csqlfn(idl):
    """Return [(meos_c_name, wrapper)] where the container family the function's name
    ends in contradicts the family its resolved wrapper ends in — a source @csqlfn
    mistag naming the sibling container's wrapper."""
    bad = []
    for f in idl["functions"]:
        wrapper = f.get("mdbC")
        if not wrapper:
            continue
        fam_fn, fam_wrapper = _container_family(f["name"]), _container_family(wrapper)
        if fam_fn and fam_wrapper and fam_fn != fam_wrapper:
            bad.append((f["name"], wrapper))
    return bad


def lint_sqlfn_case_collisions(idl, multi=None):
    """Return [(lower, [spelling, ...])] for @sqlfn names that collide
    case-insensitively but differ in case (e.g. tDistance vs tdistance).

    PostgreSQL folds unquoted identifiers to lower case, so the two spell the
    SAME SQL function and the clash is invisible in SQL / pg_regress. But the
    binding name is taken case-SENSITIVELY, and case-insensitive engines (Spark
    SQL, …) register every spelling under one UDF — so one silently shadows the
    other. A canonical binding name must have exactly ONE spelling; surface a
    casing straggler here before it reaches a binding.

    `multi` (from attach_sqlfn_map) maps a fan-out function to every SQL name it
    resolves to, so a straggler that appears only as a secondary name is still
    caught even though the catalog now stores only the primary `sqlfn`."""
    multi = multi or {}
    by_lower = {}
    for f in idl["functions"]:
        for sf in [f.get("sqlfn"), *multi.get(f["name"], [])]:
            if sf:
                by_lower.setdefault(sf.lower(), set()).add(sf)
    return sorted((lo, sorted(sp)) for lo, sp in by_lower.items() if len(sp) > 1)


def state_deployed_sqlfn(idl: dict) -> tuple[dict, int]:
    """Set ``sqlfn`` to the one SQL name every signature of a function carries.

    A wrapper's ``@sqlfn`` names one member of the family it serves: ``Set_in`` is
    tagged ``intset_in()`` and backs ``floatset_in``, ``geomset_in`` and fifteen more,
    and the signatures #attach_sqlfn_map keeps for ``floatset_in`` all carry
    ``sqlName: floatset_in``, the name its ``CREATE FUNCTION`` deploys. When every
    signature of a function carries one name, that name is the function's ``sqlfn``
    and the signatures drop the ``sqlName`` that only restated it. A function whose
    signatures carry several names keeps the tag when one of them carries it, each
    other signature its own name; when none does, as ``floatset_in`` deploys
    ``floatset_in`` and ``floatsetFromText`` under a ``Set_in`` tagged ``intset_in()``,
    its ``sqlfn`` is the name of its first signature, which #attach_sqlfn_map lists
    from the tagged wrapper first. A ``sqlfnBackingOnly`` record, as
    #classify_backing_sqlfn of parser/portable.py marks it, keeps its backing tag
    beside its ``publicSqlName``."""
    n = 0
    for f in idl.get("functions", []):
        sigs = f.get("sqlSignatures")
        if not sigs or f.get("sqlfnBackingOnly"):
            continue
        names = [s.get("sqlName", f["sqlfn"]) for s in sigs]
        if len(set(names)) != 1 and f["sqlfn"] in names:
            continue
        name = names[0]
        for s in sigs:
            if s.get("sqlName") == name:
                s.pop("sqlName")
        if name != f["sqlfn"]:
            f["sqlfn"] = name
            n += 1
    return idl, n
