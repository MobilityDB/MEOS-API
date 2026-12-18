import ast
import operator
import re
import clang.cindex
from functools import lru_cache
from pathlib import Path

from parser.families import all_families, header_family, headers_dir, subdir_family
from parser.nullable import _TAG as _NULLABLE


def _canonical_spelling(ty) -> str:
    # Return canonical type spelling, resolving anonymous typedef-struct names. A
    # record declared without a tag (`typedef struct {...} GeomVal;`) is named by its
    # typedef alone, as #parse_meos names the record itself through its typedef map,
    # so the keyword libclang writes before `(unnamed at ...)` goes with it:
    # `struct (unnamed at meos_raster.h:130:9) *` is `GeomVal *`, a type C declares,
    # where `struct GeomVal *` names a tag no header declares.
    canonical = ty.get_canonical().spelling
    if "(unnamed" not in canonical:
        return canonical
    c = ty.spelling
    base_name = re.sub(r"\bconst\b", "", c).replace("*", "").strip()
    return re.sub(r"\b(?:struct|union|enum)\s+\(unnamed(?: struct| union| enum)? at [^)]+\)"
                  r"|\(unnamed(?: struct| union| enum)? at [^)]+\)", base_name, canonical)


# Spellings that always represent a boolean type, regardless of the underlying C representation:
#   - "bool"  -> PostgreSQL style: typedef char bool  (canonical: char/CHAR_S)
#   - "_Bool" -> stub style: #define bool _Bool       (canonical: _Bool/BOOL)
_BOOL_SPELLINGS = {"bool", "_Bool"}


def find_unlisted_foreign_structs(idl) -> list:
    # A MEOS type is typedef'd, so its declared ``cType`` appears bare (``Pose
    # *``) in at least one signature; a foreign, forward-declared ABI struct is
    # never typedef'd, so it only ever appears elaborated (``struct Foo *``).
    # Any base name seen only in the elaborated form is an external type the
    # bindings handle divergently (permissive ones map it to a raw pointer,
    # conservative ones skip it).  Surface it so it is classified explicitly
    # instead of silently diverging per binding.
    elaborated, bare = set(), set()
    for fn in idl.get("functions", []):
        spellings = [p.get("cType") for p in fn.get("params", [])]
        spellings.append(fn.get("returnType", {}).get("c"))
        for sp in spellings:
            if not isinstance(sp, str) or "*" not in sp:
                continue
            base = re.sub(r"\b(const|struct)\b|\*", " ", sp).strip()
            if not base:
                continue
            (elaborated if re.search(r"\bstruct\b", sp) else bare).add(base)
    return sorted(elaborated - bare)


def _bool_norm(spelling: str) -> str:
    # Normalise clang's ``_Bool`` keyword to the ``bool`` spelling the catalog
    # uses, token-wise so pointer/const forms (``_Bool *``, ``const _Bool *``)
    # normalise too — clang spells the pointee's underlying keyword, not the
    # ``bool`` macro.
    return re.sub(r"\b_Bool\b", "bool", spelling)


def _c_spelling(ty) -> str:
    # Return the declared C spelling, with ``_Bool`` normalised to ``"bool"``.
    # Two bool representations arise depending on which postgres_int_defs.h is
    # in play:
    # - PostgreSQL headers: ``typedef char bool``  -> spelling already ``"bool"``
    # - Stub header:        ``#define bool _Bool`` -> spelling is ``"_Bool"``
    return _bool_norm(ty.spelling)


# Canonical spellings of plain C scalars/builtins.
_SCALAR_CANON = {
    "void", "_Bool", "bool", "char", "signed char", "unsigned char",
    "short", "unsigned short", "int", "unsigned int", "long",
    "unsigned long", "long long", "unsigned long long",
    "float", "double", "long double",
}
# Named opaque types that the PostgreSQL *stub* headers collapse to a bare
# scalar even without a pointer (type-erased values). Kept by name so they
# read as themselves, not as the stub's underlying integer.
_EXPLICIT_OPAQUE = {"Datum"}


def _strip(s: str) -> str:
    return " ".join(
        re.sub(r"\b(const|volatile|struct|union|enum)\b", " ", s)
        .replace("*", " ").split()
    )


def _preserved_opaque(ty) -> str | None:
    """Keep the *declared* name of opaque types the PG stubs canonicalise to
    a bare scalar (``Interval *`` / ``text *`` -> ``const int *``, ``Datum``
    -> ``unsigned long``). A pointer whose typedef'd pointee resolves to a
    plain scalar is, in practice, always a stubbed opaque struct — so the
    declared spelling is the truthful one. Genuine scalar pointers
    (``int *result``) are unaffected: their pointee is a builtin, not a
    distinct typedef name.
    """
    if ty.kind == clang.cindex.TypeKind.POINTER:
        pointee = ty.get_pointee()
        dname = _strip(pointee.spelling)
        cname = _strip(pointee.get_canonical().spelling)
        if (dname and dname not in _SCALAR_CANON and "(" not in dname
                and cname in _SCALAR_CANON and dname != cname):
            return ty.spelling.replace("_Bool", "bool")
        return None
    if _strip(ty.spelling) in _EXPLICIT_OPAQUE:
        return _strip(ty.spelling)
    return None


def _canonical_c_spelling(ty) -> str:
    # Like ``_canonical_spelling`` but normalises boolean types to ``"bool"``.
    # Handles:
    # - PostgreSQL ``typedef char bool``: spelling ``"bool"``, kind CHAR_S
    # - Stub ``#define bool _Bool``:      spelling ``"_Bool"``, kind BOOL
    spelling = ty.spelling
    if spelling in _BOOL_SPELLINGS:
        return "bool"
    # Fallback: also catch _Bool reached through other typedef chains
    if ty.get_canonical().kind == clang.cindex.TypeKind.BOOL:
        return "bool"
    preserved = _preserved_opaque(ty)
    if preserved is not None:
        return _bool_norm(preserved)
    return _bool_norm(_canonical_spelling(ty))


# -----------------------------------------------------------------------------
# Family classification
#
# MobilityDB groups its optional type families in dedicated subdirectories of
# ``meos/include``, one per family named by MobilityDB's ``ALL`` list, each
# fronted by a top-level public ``meos_<family>.h`` header. That list is the
# single source of truth for family membership: a binding gates a family in or
# out purely by this field, so edge builds can drop unused families (e.g.
# ``POINTCLOUD``) to shrink their footprint. Everything else — the temporal
# core, the base ``geo``/tpoint types the families build on, and the shared
# top-level headers — is ``CORE`` and always emitted.
# -----------------------------------------------------------------------------
#: A family's declarations do not all live in the family's own header. A shared
#: header carries a few under ``#if <FAMILY>``, which MobilityDB compiles out when
#: the family is off — three in ``meos.h`` at the time of writing
#: (``rtree_create_tpcbox``, ``sptree_create_tpcbox``, ``meos_initialize_pointcloud``,
#: all under ``#if POINTCLOUD``). The path says ``meos.h``, so a path-only
#: classification calls them ``CORE``, and a consumer gating on the family field
#: emits them unconditionally: the declaration is gone from its build and the
#: symbol is absent from its library, so the wrapper fails to compile or fails to
#: link. Reading the guard is what makes the field answer for those too.
#:
#: `#else` ends the family's region rather than continuing it: the alternative
#: branch is the one taken when the family is OFF, so nothing in it belongs to the
#: family.
_GUARD_OPEN = re.compile(
    r"^\s*#\s*if(?:def)?\s+(?:defined\s*\(\s*)?([A-Z][A-Z0-9_]*)\s*\)?\s*$")
_GUARD_ELSE = re.compile(r"^\s*#\s*el(?:se|if)\b")
_GUARD_CLOSE = re.compile(r"^\s*#\s*endif\b")


@lru_cache(maxsize=None)
def _guard_families(loc_path: str) -> tuple:
    """Per-line family guard for a header: ``line number -> family or None``.

    Returned as a tuple indexed by 1-based line, so a lookup is a subscript. A
    header that cannot be read guards nothing, which is the same answer a header
    with no family guard gives.
    """
    families = set(all_families())
    try:
        lines = Path(loc_path).read_text(errors="ignore").splitlines()
    except OSError:
        return ()
    out = [None] * (len(lines) + 1)
    stack = []
    for i, line in enumerate(lines, start=1):
        m = _GUARD_OPEN.match(line)
        if m:
            stack.append(m.group(1) if m.group(1) in families else None)
            out[i] = None
            continue
        if _GUARD_CLOSE.match(line):
            if stack:
                stack.pop()
            out[i] = None
            continue
        if _GUARD_ELSE.match(line):
            if stack:
                stack[-1] = None
            out[i] = None
            continue
        out[i] = next((f for f in reversed(stack) if f is not None), None)
    return tuple(out)


def _family_of(loc_path: str, line: int = 0) -> str:
    """Classify a declaration into its optional family, or ``CORE``.

    The guard the declaration sits under is read first, because it is the one
    signal that answers for a family's declarations placed outside the family's
    own header. Otherwise the family is taken from the header's parent directory
    (the canonical grouping), then from the top-level ``meos_<family>.h`` public
    headers by name. Every mapping derives from MobilityDB's own ``ALL`` family
    list, so a family added there is classified here with no edit. Anything
    unmatched (temporal core, base geo, shared headers) is ``CORE`` and always
    emitted.
    """
    guards = _guard_families(loc_path)
    if 0 < line < len(guards) and guards[line] is not None:
        return guards[line]
    path = Path(loc_path)
    fam = subdir_family().get(path.parent.name)
    if fam is not None:
        return fam
    return header_family().get(path.name, "CORE")


def _include_of(loc_path: str) -> str:
    """The path a binding `#include`s the declaring header by: its path under the header
    tree the catalog parses (#headers_dir), which for the installed headers provision-meos
    reads is its path under the install include directory (`pointcloud/pgsql_compat.h`).
    A header read from outside that tree, as run.py reads the `pg_*.h` set of a source
    checkout, installs at the include root, so its name is its path. Beside #_family_of,
    which classifies the same location."""
    path = Path(loc_path)
    root = headers_dir()
    if root is not None:
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return path.name


#: A first-party header states MobilityDB's licence in its opening block; a header
#: vendored from another project states that project's. MobilityDB's own `license_check`
#: CI job holds every first-party file to that block, so it is an enforced invariant
#: rather than a convention, and reading it needs no list of vendored file names.
_OWN_LICENCE = "This MobilityDB code"
_vendored_cache: dict = {}


def _is_vendored(loc_path: str) -> bool:
    """Whether the declaring header comes from a vendored project rather than MobilityDB.

    A vendored library is linked as a static archive, so the linker pulls in only the
    objects MEOS references while the header keeps declaring the whole library: those
    declarations are real API of that library and belong in the catalog, but they are not
    MEOS's surface and libmeos exports only the part it links. Marking them lets a consumer
    hold MEOS's own declarations to the export invariant without either dropping the
    vendored functions that ARE exported or asserting something untrue about the rest.
    """
    hit = _vendored_cache.get(loc_path)
    if hit is None:
        try:
            head = Path(loc_path).read_text(errors="ignore")[:4096]
            hit = _OWN_LICENCE not in head
        except OSError:
            hit = False
        _vendored_cache[loc_path] = hit
    return hit


def extract_function(node) -> dict:
    """A function, its result and its named parameters. A function whose prototype ends in
    `...` (`meos_error`) states `variadic`, so a binding declares the trailing arguments
    the C ABI passes; a fixed-arity function states none, as #extract_struct states a
    `sizeBytes` only where the unit lays the record out."""
    return {
        "name": node.spelling,
        "file": Path(node.location.file.name).name,
        "include": _include_of(node.location.file.name),
        "family": _family_of(node.location.file.name, node.location.line),
        "vendored": _is_vendored(node.location.file.name),
        "returnType": {
            "c": _c_spelling(node.result_type),
            "canonical": _canonical_c_spelling(node.result_type),
        },
        "params": [
            {
                "name": arg.spelling or f"arg{i}",
                "cType": _c_spelling(arg.type),
                "canonical": _canonical_c_spelling(arg.type),
            }
            for i, arg in enumerate(node.get_arguments())
        ],
        **({"variadic": True} if node.type.is_function_variadic() else {}),
    }


def callback_proto(node):
    """The function type a typedef names through one pointer (`typedef void
    (*error_handler_fn)(int, int, const char *)`), or None for any other typedef."""
    target = node.underlying_typedef_type.get_canonical()
    if target.kind != clang.cindex.TypeKind.POINTER:
        return None
    proto = target.get_pointee()
    if proto.kind not in (clang.cindex.TypeKind.FUNCTIONPROTO,
                          clang.cindex.TypeKind.FUNCTIONNOPROTO):
        return None
    return proto


def extract_callback(node, proto) -> dict:
    """A function-pointer typedef, as #extract_function states a function: its result
    and its parameters, named where the typedef names them, and `variadic` where its
    prototype ends in `...`. A binding declares the callback a function takes or a
    caller installs (`meos_initialize_interrupt_handler(interrupt_handler_fn)`) as a
    typed function pointer, not as an opaque record."""
    # The spellings come from the declaration, as #extract_function reads them from its
    # cursors, so a `Datum` or a `size_t` keeps its name; the canonical function type
    # #callback_proto returns has resolved them to the host's integers.
    parms = [c for c in node.get_children()
             if c.kind == clang.cindex.CursorKind.PARM_DECL]
    args = list(proto.argument_types()) if \
        proto.kind == clang.cindex.TypeKind.FUNCTIONPROTO else []
    types = [c.type for c in parms] if len(parms) == len(args) else args
    declared = node.underlying_typedef_type
    pointee = declared.get_pointee() if declared.kind == clang.cindex.TypeKind.POINTER \
        else None
    result = pointee.get_result() if pointee is not None and pointee.kind in (
        clang.cindex.TypeKind.FUNCTIONPROTO, clang.cindex.TypeKind.FUNCTIONNOPROTO) \
        else proto.get_result()
    return {
        "name": node.spelling,
        "file": Path(node.location.file.name).name,
        "include": _include_of(node.location.file.name),
        "family": _family_of(node.location.file.name, node.location.line),
        "vendored": _is_vendored(node.location.file.name),
        "returnType": {
            "c": _c_spelling(result),
            "canonical": _canonical_c_spelling(result),
        },
        "params": [
            {
                "name": (parms[i].spelling if i < len(parms) and parms[i].spelling
                         else f"arg{i}"),
                "cType": _c_spelling(t),
                "canonical": _canonical_c_spelling(t),
            }
            for i, t in enumerate(types)
        ],
        **({"variadic": True} if proto.kind == clang.cindex.TypeKind.FUNCTIONPROTO
           and proto.is_function_variadic() else {}),
    }


def extract_struct(node) -> dict:
    """A structure, its fields at the offset clang lays each at and, when the unit
    defines it, the bytes clang lays the whole record in (`sizeBytes`), the trailing
    padding included: the image of a value whose type is the structure (a `Span`, an
    `STBox`) is that many bytes, at an address a multiple of `alignBytes`, the
    alignment clang gives the record. A structure only declared (`struct NumericData;`)
    has no size nor alignment and states neither, as #extract_enum states a value's
    `doc` only where the value carries one. A field states `sqlName` only where its
    comment carries `@sqlname` (#_sql_name), and `nullable` only where it carries
    `@nullable`."""
    size = node.type.get_size()
    return {
        "name": node.spelling,
        "file": Path(node.location.file.name).name,
        "include": _include_of(node.location.file.name),
        "family": _family_of(node.location.file.name, node.location.line),
        "vendored": _is_vendored(node.location.file.name),
        **({"sizeBytes": size} if size >= 0 else {}),
        **({"alignBytes": node.type.get_align()} if size >= 0 else {}),
        "fields": [
            {
                "name": f.spelling,
                "cType": _c_spelling(f.type),
                # spelled as #extract_callback spells a parameter's
                "canonical": _canonical_c_spelling(f.type),
                "offset_bits": node.type.get_offset(f.spelling),
                **({"sqlName": n} if (n := _sql_name(f.raw_comment)) else {}),
                # a field its comment tags @nullable may hold NULL, read by the pattern a
                # @param entry is read by (#_TAG of parser/nullable.py)
                **({"nullable": True} if _NULLABLE.search(f.raw_comment or "") else {}),
            }
            for f in node.get_children()
            if f.kind == clang.cindex.CursorKind.FIELD_DECL
        ],
    }


# The name a field has in SQL, ending its comment: `/**< ... @sqlname dim_no */`.
_SQLNAME = re.compile(r"@sqlname\s+([A-Za-z_]\w*)")


def _sql_name(raw: str | None) -> str | None:
    """The name `@sqlname` gives a structure's field in SQL, or `None` when its comment
    states none: a struct whose values cross into SQL as rows states the name of each
    column there (the fields of `PCDimensionSpec` are those of `pointcloud_dimensions`),
    and a binding builds the keys of its structured value from it."""
    m = _SQLNAME.search(raw or "")
    return m.group(1) if m else None


def _comment_text(raw: str) -> str:
    """The text of a doc comment, its `/**`, `/**<`, `*/` and leading `*` removed and
    nothing else. The parser has no routine keeping a comment's text, only ones blanking it
    (#strip_comments of parser/temporaltypes.py); libclang's brief comment reads `@>` as a
    Doxygen command and drops the `@`, so an operator a comment names (`` `@>` operator ``)
    survives only in the raw text."""
    text = re.sub(r"^/\*\*<?|\*/$", "", raw.strip())
    return " ".join(line.strip().lstrip("*").strip() for line in text.splitlines()).strip()


def extract_enum(node) -> dict:
    return {
        "name": node.spelling,
        "file": Path(node.location.file.name).name,
        "include": _include_of(node.location.file.name),
        "family": _family_of(node.location.file.name, node.location.line),
        "vendored": _is_vendored(node.location.file.name),
        "values": [
            {
                "name": v.spelling,
                "value": v.enum_value,
                # the value's doc comment, `/**< ... */`, which states what a value
                # serves (#index_searches of parser/indexsearch.py reads its operator)
                **({"doc": _comment_text(v.raw_comment)} if v.raw_comment else {}),
            }
            for v in node.get_children()
            if v.kind == clang.cindex.CursorKind.ENUM_CONSTANT_DECL
        ],
    }


# The operators an integer constant expression of a public macro is written with,
# as liblwgeom writes ``SRID_INVALID (999999 + 2)``.
_INT_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.LShift: operator.lshift, ast.RShift: operator.rshift,
    ast.BitOr: operator.or_, ast.BitAnd: operator.and_,
}


def integer_value(body: str) -> int | None:
    """The value of a macro body that is an integer literal, or an expression of
    integer literals, parentheses and #_INT_OPS; ``None`` for any other body."""
    try:
        return int(body.replace(" ", ""), 0)
    except ValueError:
        pass
    try:
        tree = ast.parse(body.strip(), mode="eval").body
    except SyntaxError:
        return None

    def value(node):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            v = value(node.operand)
            return None if v is None else -v
        if isinstance(node, ast.BinOp) and type(node.op) in _INT_OPS:
            left, right = value(node.left), value(node.right)
            if left is None or right is None:
                return None
            return _INT_OPS[type(node.op)](left, right)
        return None

    return value(tree)


def extract_macro(node) -> dict | None:
    """Extract a public object-like integer ``#define`` macro.

    The MEOS public headers expose a handful of integer constants as
    ``#define`` object-like macros rather than ``enum`` values — the WKB / WKT
    output-variant flags (``WKB_NDR``, ``WKB_EXTENDED`` …), the ``MEOS_FLAG_*``
    bit masks, and similar. They are part of the public API surface (a binding's
    FFI must carry them: ``meos-rs`` uses ``WKB_EXTENDED`` / ``WKB_NDR`` /
    ``WKB_XDR`` to select a WKB variant), but ``enum`` extraction never sees them
    because they are preprocessor definitions.

    Only object-like macros whose body is an integer literal, or an expression
    of integer literals #integer_value evaluates, are extracted (the constants a
    binding can project as a typed constant); function-like macros and string
    macros are skipped.
    """
    toks = list(node.get_tokens())
    tokens = [t.spelling for t in toks]
    # tokens[0] is the macro name; a function-like macro has "(" right after it,
    # with no space between, where an object-like body such as
    # `SRID_INVALID (999999 + 2)` starts with "(" after a space.
    if len(tokens) < 2 or (tokens[1] == "(" and
                           toks[1].extent.start.offset == toks[0].extent.end.offset):
        return None
    value = integer_value(" ".join(tokens[1:]))
    if value is None:
        return None
    return {
        "name": node.spelling,
        "file": Path(node.location.file.name).name,
        "include": _include_of(node.location.file.name),
        "family": _family_of(node.location.file.name, node.location.line),
        "vendored": _is_vendored(node.location.file.name),
        "value": value,
    }
