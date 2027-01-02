import json
import os
import subprocess
import sys
from pathlib import Path

from parser.aggregates import attach_aggregates
from parser.altsqlfn import attach_aggregate_alt_sql_names, attach_alt_sql_names
from parser.boundargs import (
    attach_call_literals,
    attach_null_default_binds,
    attach_type_derived_args,
    merge_boundargs,
    merge_sql_arg_params,
    resolve_bound_names,
    strip_call_literals,
)
from parser.codecs import state_type_encodings
from parser.compositions import attach_compositions, attach_wrapper_compositions
from parser.covering import attach_temporal_covering
from parser.doxygroup import attach_groups
from parser.enrich import enrich_idl, restate_wire
from parser.enumtext import attach_enum_text
from parser.extractors import find_unlisted_foreign_structs
from parser.families import all_families, use_headers_dir
from parser.header_types import reconcile
from parser.indexsearch import attach_index_search, attach_operators
from parser.nullable import attach_function_docs, extract_param_docs, merge_nullable, merge_nullable_elements
from parser.nullresult import attach_null_result
from parser.object_model import attach_object_model, check_named_arrays, find_mobilitydb_src, narrow_operators
from parser.outparam import extract_param_names, merge_outparams
from parser.ownership import attach_output_ownership, attach_ownership
from parser.parser import merge_meta, parse_all_headers
from parser.portable import attach_portable_aliases, attach_position_names, classify_backing_sqlfn
from parser.readable import attach_readable_names
from parser.serialized import attach_serialized
from parser.shapeinfer import (
    attach_array_releases,
    attach_counted_array_returns,
    attach_documented_output_counts,
    attach_struct_input_arrays,
    infer_shapes,
)
from parser.sqlcasts import attach_sql_casts
from parser.sqlfn import (
    attach_aggfn_map,
    attach_array_shapes,
    attach_claims_fit,
    attach_declared_signatures,
    attach_input_shapes,
    attach_row_sources,
    attach_rows_function,
    attach_sqlaggfn_map,
    attach_sqlfn_map,
    lint_container_family_csqlfn,
    lint_ea_sqlfn,
    lint_positional_sqlfn,
    lint_sqlfn_case_collisions,
    state_deployed_sqlfn,
)
from parser.sqltypes import attach_sql_types
from parser.temporaltypes import attach_temporal_types
from parser.typerecover import normalize_canonical, postgres_scalar_names, recover_collapsed_types
from parser.typerelations import attach_type_relations
from parser.typesupport import attach_type_support

HEADERS_DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("./meos/include")
META_PATH = Path("./meta/meos-meta.json")
PORTABLE_PATH = Path("./meta/portable-aliases.json")
COVERING_PATH = Path("./meta/temporal-covering.json")
OBJMODEL_PATH = Path("./meta/object-model.json")
OUTPUT_DIR = Path("./output")

# MobilityDB C sources for the error-contract scan. Explicit argv[2] wins;
# otherwise resolved (env / _mobilitydb sparse checkout / src sibling).
# Absent → honest source-unavailable signal, never a fabricated empty set.
MOBILITYDB_SRC = Path(sys.argv[2]) if len(sys.argv) > 2 else find_mobilitydb_src(HEADERS_DIR)

# The families are read from the checkout's CMakeLists.txt; name the header tree
# so a caller that cloned MobilityDB itself and passes only its headers (the
# OpenAPI regeneration does) locates that checkout without exporting a variable.
use_headers_dir(HEADERS_DIR)


def _source_commit():
    """The MobilityDB commit these headers/sources were derived from, stamped into the catalog so
    ANY consumer (a binding, or the non-stale gate) proves the artifact's freshness by comparing it
    to live upstream master — never by inspecting the directory a vendored copy happens to sit in
    (that proxy is blind to a catalog vendored inside an unrelated binding repo). Resolved from the
    git checkout that actually provided the source; None if the source is not a git checkout (e.g. a
    release tarball) — the consumer then treats freshness as unprovable, the correct safe default."""
    cands = []
    for base in (os.environ.get("MDB_SRC_ROOT"), str(HEADERS_DIR), str(MOBILITYDB_SRC)):
        if not base:
            continue
        p = Path(base).resolve()
        cands += [p, p.parent, p.parent.parent]
    for d in cands:
        try:
            r = subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        except Exception:
            continue
        sha = r.stdout.strip()
        if r.returncode == 0 and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha):
            return sha
    return None


def _public_pgtypes_headers() -> tuple[Path, ...]:
    """MobilityDB's vendored PostgreSQL base-type headers, when they sit outside HEADERS_DIR.

    MobilityDB keeps the PostgreSQL 18 base types in a `pgtypes/` library at the repo root and
    installs the `pg_*.h` set into the include prefix, so they are as public as `meos.h`.
    Reading an INSTALLED prefix therefore already covers them and this adds nothing; reading
    the source tree points at `meos/include`, which does not contain them, and without this the
    catalog silently loses the whole base-type surface (`interval_make`, the base I/O
    functions, …) — the same ref then yields two different catalogs depending on the header
    root. The internal umbrella `pgtypes.h` is not installed and is not read: it declares the
    `pg_`-prefixed twins (`pg_date_in` beside the public `date_in`) through which the
    PostgreSQL extension build reaches the names PostgreSQL also owns, and the helpers only
    pgtypes and MEOS call, none of them reachable from an installed MEOS.
    """
    root = Path(os.environ.get("MDB_SRC_ROOT", "./_mobilitydb")) / "pgtypes"
    if not root.is_dir():
        return ()
    seen = {p.name for p in HEADERS_DIR.glob("**/*.h")}
    candidates = sorted(root.glob("pg_*.h"))
    headers = [
        h
        for h in candidates
        # pg_config*.h carry PostgreSQL's build configuration, not API; the
        # install set leaves them behind and so does the catalog.
        if h.is_file() and not h.name.startswith("pg_config") and h.name not in seen
    ]
    return tuple(headers)


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Parse C headers
    print(f"[1/4] Parsing {HEADERS_DIR}...", file=sys.stderr)
    pgtypes = _public_pgtypes_headers()
    if pgtypes:
        print(f"      + {len(pgtypes)} vendored pgtypes headers from {pgtypes[0].parent}", file=sys.stderr)
    idl = parse_all_headers(HEADERS_DIR, pgtypes)

    # 1b. Recover PG-vendored C types the preprocessor collapsed to int
    #     (bool / int64 / Timestamp(Tz) / H3Index) from the header text.
    #     No-op when the headers parse those types correctly.
    idl, rec = recover_collapsed_types(idl, HEADERS_DIR)
    if rec["returns"] or rec["params"]:
        print(
            f"      recovered {rec['returns']} return types, {rec['params']} params from collapsed int", file=sys.stderr
        )

    # 1c. Restore opaque pointer types the PG stub headers #define'd to int,
    #     from the header source. Scalar typedefs already resolved by
    #     recover_collapsed_types (H3Index/Quadbin -> uint64_t) are left intact.
    idl = reconcile(idl, HEADERS_DIR)

    # 1d. Re-spell each slot's `canonical` as the MEOS typedef its `cType` names,
    #     not libclang's platform resolution. The self-contained (installed)
    #     header parse resolves TimestampTz -> long and Jsonb * -> varlena *; the
    #     source parse leaves them as the typedef. Deriving canonical from the
    #     faithful cType makes both parses agree, so a binding generator (which
    #     keys on canonical) marshals timestamps/jsonb rather than dropping them.
    idl, ncanon = normalize_canonical(
        idl, postgres_scalar_names(Path(os.environ.get("MDB_SRC_ROOT", "./_mobilitydb")) / "pgtypes")
    )
    if ncanon:
        print(f"      normalized {ncanon} canonical spellings to the cType typedef", file=sys.stderr)

    # 1d. Generate the codegen `shape` from the signatures + Doxygen, replacing
    #     the hand-maintained meta stub.  inputArrays/outputArrays/arrayReturn
    #     come from the parameter forms; nullable comes from the C
    #     `@param ... @nullable` SoT.
    idl, sh = infer_shapes(idl)
    print(
        f"      inferred shape: {sh['arrayReturn']} array returns, "
        f"{sh['outputArrays']} output arrays, "
        f"{sh['inputArrays']} input arrays",
        file=sys.stderr,
    )
    # The `@nullable` / `@param[out]` Doxygen tags live in the MEOS C *source*
    # (meos/src/**/*.c), not the parsed header tree. On the build-libmeos path
    # HEADERS_DIR is the INSTALLED headers (generated meos_export.h, no src/), so
    # scan from the source checkout (MDB_SRC_ROOT/meos) — the same root the
    # @sqlfn/@ingroup maps use — and fall back to the header tree's parent when
    # the headers are themselves a source checkout (no MDB_SRC_ROOT).
    _src_root = Path(os.environ["MDB_SRC_ROOT"]) / "meos" if os.environ.get("MDB_SRC_ROOT") else HEADERS_DIR.parent
    _doxy_root = _src_root if (_src_root / "src").is_dir() else HEADERS_DIR.parent
    idl, nn = merge_nullable(idl, _doxy_root)
    print(f"      nullable params from Doxygen `@nullable`: {nn}", file=sys.stderr)
    idl, nne = merge_nullable_elements(idl, _doxy_root)
    print(f"      arrays with NULL elements from Doxygen `@nullable_elements`: {nne}", file=sys.stderr)
    idl, ndoc = attach_function_docs(idl, _doxy_root)
    print(f"      function docs from Doxygen `@brief`: {ndoc}", file=sys.stderr)
    _param_docs = extract_param_docs(_doxy_root)
    idl, nsa = attach_struct_input_arrays(idl, _param_docs)
    print(f"      input arrays of structs from Doxygen `Array of`: {nsa}", file=sys.stderr)
    idl, noc = attach_documented_output_counts(idl, _param_docs)
    print(f"      output counts from Doxygen `in the output array`: {noc}", file=sys.stderr)
    idl, ncr = attach_counted_array_returns(idl)
    print(f"      array returns as long as an input array: {ncr}", file=sys.stderr)
    idl, nrel = attach_array_releases(idl, _param_docs)
    print(f"      array returns released by a function documented for them: {nrel}", file=sys.stderr)
    # Who owns each pointer result and each @param[in,out] pointer, and the function
    # releasing a type that is not released by free: what a binding needs to release
    # every value it holds, read from MEOS's C and Doxygen rather than written per binding.
    idl, own = attach_ownership(idl, _doxy_root)
    print(
        f"      ownership: {own['caller']} caller-owned results ({own['releasedBy']} "
        f"released by their type's function), {own['borrowed']} borrowed; "
        f"{own['freed']} freed, {own['replaced']} replaced, "
        f"{own['mutated']} mutated and {own['borrowedParams']} borrowed parameters, "
        f"{own['conditional']} on a bool parameter",
        file=sys.stderr,
    )
    for t, fns in sorted(own["several"].items()):
        print(f"      ⚠ {t} has {len(fns)} releasers ({', '.join(fns)}): no releasedBy", file=sys.stderr)
    print(
        f"      release: {own['free']} caller-owned results released by free; "
        f"{sum(own['unreleased'].values())} of "
        f"{len(own['unreleased'])} types no rule releases whole",
        file=sys.stderr,
    )
    for t, n in sorted(own["unreleased"].items()):
        print(f"        {t}: {n}", file=sys.stderr)
    idl, no, out_drift = merge_outparams(idl, _doxy_root)
    print(f"      out params from Doxygen `@param[out]`: {no}", file=sys.stderr)
    idl, nov = attach_output_ownership(idl, _doxy_root)
    print(f"      caller-owned values written through an out param: {nov}", file=sys.stderr)
    if out_drift:
        print(
            f"      ⚠ {len(out_drift)} @param[out] tag(s) disagree with the C signature "
            f"(manual-maintenance drift — clean at the MEOS source):",
            file=sys.stderr,
        )
        for fn, pn, reason in out_drift:
            print(f"          {fn}({pn}) — {reason}", file=sys.stderr)

    # 1e. Attach the doxygen @ingroup groups BEFORE enrich: the catalog `api`
    #     field derives from the group (public unless the group is
    #     `meos_internal_*` or absent), so the group must already be attached when
    #     enrich computes api and the api-dependent network projection.
    _grp_root = Path(os.environ.get("MDB_SRC_ROOT", "./_mobilitydb"))
    if (_grp_root / "meos" / "src").exists():
        idl, ngrp = attach_groups(idl, _grp_root / "meos" / "src", _grp_root / "pgtypes")
        print(f"      attached {ngrp} doxygen @ingroup groups", file=sys.stderr)

        # A trailing input's default is the literal MEOS's own calls pass for a parameter
        # of its name, where they pass one alone (typmod reads -1).
        idl, ncall = attach_call_literals(idl, _grp_root / "meos" / "src")
        print(f"      parameters MEOS's calls pass one literal: {ncall}", file=sys.stderr)

    # 1f. Derive service-projection metadata (category / encodings / network).
    #     Runs before the merge so manual annotations override the heuristics.
    idl = enrich_idl(idl)

    # 2. Merge with manual metadata
    if META_PATH.exists():
        print(f"[2/4] Merging with {META_PATH}...", file=sys.stderr)
        idl = merge_meta(idl, META_PATH)
    else:
        print(f"[2/4] No meta found at {META_PATH}, skipping.", file=sys.stderr)

    # 3. Attach the canonical portable bare-name mapping (codegen truth)
    print(f"[3/4] Attaching portable aliases from {PORTABLE_PATH}...", file=sys.stderr)
    idl = attach_portable_aliases(idl, PORTABLE_PATH)

    # 4. Attach the SQL-name map (@sqlfn/@sqlop) from the vendored source.
    #    The source root is overridable (MDB_SRC_ROOT) so a binding can point the
    #    @sqlfn/@ingroup extraction at the SAME pinned checkout as the headers,
    #    keeping the catalog reproducibly equivalent to that pin.
    SRC_ROOT = Path(os.environ.get("MDB_SRC_ROOT", "./_mobilitydb"))
    MEOS_SRC = SRC_ROOT / "meos" / "src"
    MDB_SRC = SRC_ROOT / "mobilitydb" / "src"
    SQL_SRC = SRC_ROOT / "mobilitydb" / "sql"
    if MEOS_SRC.exists() and MDB_SRC.exists():
        idl, nsql, sqlfn_multi = attach_sqlfn_map(idl, MEOS_SRC, MDB_SRC, SQL_SRC)
        print(f"[4/4] Attached {nsql} @sqlfn SQL names", file=sys.stderr)
        # Aggregate identity: @csqlaggfn names the SQL aggregate (setUnion /
        # spanUnion / spansetUnion) each transition/combine/final function
        # implements, so an aggregate member is distinguishable from the identically
        # named binary set/span union function. One-hop, faithful to the source tag.
        idl, nagg = attach_aggfn_map(idl, MEOS_SRC)
        print(f"      Attached {nagg} @csqlaggfn aggregate-role names", file=sys.stderr)
        # The MEOS function that finds the rows of a set-returning one, from @csqlrows: an
        # engine planning a query counts the rows with it. It reads the `api` of enrich and
        # the out-parameters, both attached above.
        idl, nrowsfn, rows_errors = attach_rows_function(idl, MEOS_SRC)
        if rows_errors:
            raise ValueError("@csqlrows tags naming no function of the rows:\n  " + "\n  ".join(rows_errors))
        print(f"      Attached {nrowsfn} @csqlrows functions finding the rows of another", file=sys.stderr)
        # The SQL aggregate a member serves, from @sqlaggfn on its PG wrapper. It
        # rides the same @csqlfn chain as `sqlfn`, and holds the name a binding
        # registers the aggregate under, so `sqlfn` is free to state the CREATE
        # FUNCTION the wrapper backs rather than the aggregate above it.
        idl, naggfn = attach_sqlaggfn_map(idl, MEOS_SRC, MDB_SRC)
        print(f"      Attached {naggfn} @sqlaggfn SQL aggregate names", file=sys.stderr)
        # Whether the answer can be ABSENT, which no C return type states: the PG
        # wrapper guards PG_RETURN_NULL with the condition, and that guard is the
        # SQL contract. It rides the same @csqlfn chain, so it runs after sqlfn
        # has set `mdbC`. Without it a binding has to invent a convention for
        # absence, and each one invents a different one.
        idl, nnullres, unstated = attach_null_result(idl, MDB_SRC)
        nnoans = sum(1 for f in idl["functions"] if "noAnswer" in (f.get("shape") or {}))
        print(f"      Attached {nnullres} nullable-result guards, {nnoans} no-answer encodings", file=sys.stderr)
        for name in unstated:
            print(f"      no encoding states the absence of {name}", file=sys.stderr)
        for f in idl["functions"]:
            shape = f.get("shape") or {}
            if shape.get("noAnswer") not in (None, "null", "false") and "noAnswerTest" not in shape:
                print(
                    f"      no macro states the value of the {shape['noAnswer']} answer of {f['name']}", file=sys.stderr
                )
        # Guard: a copy-paste @csqlfn in meos/src can point an ever/always function at
        # the opposite-prefix wrapper (eintersects_* tagged #Aintersects_*), flipping its
        # SQL name and breaking the binding overload dispatch. The parser is faithful, so
        # surface the SOURCE mistag here rather than ship a wrong catalog silently.
        ea_bad = lint_ea_sqlfn(idl)
        if ea_bad:
            print(
                f"      ⚠ {len(ea_bad)} @csqlfn e/a-prefix mistag(es) in meos/src "
                f"(fix at source — wrong @sqlfn resolved):",
                file=sys.stderr,
            )
            for cname, sf in ea_bad:
                print(f"        {cname} -> @sqlfn {sf}", file=sys.stderr)
        # Guard: @sqlfn names that differ only by case (e.g. tDistance vs tdistance)
        # are the SAME SQL function (PostgreSQL folds the identifier) but DISTINCT
        # binding names — a case-insensitive engine (Spark SQL) registers both under
        # one UDF, so one silently shadows the other. Invisible in SQL; surface the
        # casing straggler here, to be fixed at the MEOS-C @sqlfn source.
        case_bad = lint_sqlfn_case_collisions(idl, sqlfn_multi)
        if case_bad:
            print(
                f"      ⚠ {len(case_bad)} @sqlfn case-collision(s) (pick ONE canonical "
                f"spelling at the MEOS-C source — binding-breaking otherwise):",
                file=sys.stderr,
            )
            for _lo, spellings in case_bad:
                print(f"        {' vs '.join(spellings)}", file=sys.stderr)
        # Guard: a relative-position function whose name prefix (before_/left_/...)
        # disagrees with its resolved @sqlfn — a shared value/time position wrapper
        # whose single @sqlfn mis-names the other axis (before_span_* -> left). The
        # name prefix is the SoT; fix the @csqlfn / add a dedicated wrapper at source.
        pos_bad = lint_positional_sqlfn(idl)
        if pos_bad:
            print(
                f"      ⚠ {len(pos_bad)} positional name/@sqlfn mismatch(es) (a time-axis "
                f"function resolved to the value name or vice versa — fix at source):",
                file=sys.stderr,
            )
            for cname, sf in pos_bad:
                print(f"        {cname} -> @sqlfn {sf}", file=sys.stderr)
        # Guard: a function whose name ends in the container it takes (_tstzset, _spanset)
        # resolved to a wrapper over a DIFFERENT container. The wrapper exists and is
        # reachable, so the name checks pass while the catalog carries the SQL surface of
        # the sibling overload. The function name is the SoT; fix the @csqlfn at source.
        fam_bad = lint_container_family_csqlfn(idl)
        if fam_bad:
            print(
                f"      ⚠ {len(fam_bad)} @csqlfn container-family mismatch(es) (the wrapper "
                f"takes a different container than the function — fix at source):",
                file=sys.stderr,
            )
            for cname, wrapper in fam_bad:
                print(f"        {cname} -> {wrapper}", file=sys.stderr)

        # Now that both the @sqlfn/@sqlop map (step 4) and the portable bare-name map
        # (step 3) are attached, classify the shared bounding-box BACKING tags of a bare
        # name (same_bbox) so bindings register the bare public name, not the
        # catalog-only backing tag.
        idl = classify_backing_sqlfn(idl)
        nbo = sum(1 for f in idl.get("functions", []) if f.get("sqlfnBackingOnly"))
        print(f"      Flagged {nbo} bbox-topological backing @sqlfn tag(s) (sqlfnBackingOnly)", file=sys.stderr)
        # A function whose signatures all carry one SQL name takes it as its sqlfn,
        # in place of the family member its wrapper's tag names.
        idl, ndep = state_deployed_sqlfn(idl)
        print(f"      sqlfn set to the one name its signatures carry: {ndep}", file=sys.stderr)
        # Each topological and position signature states the index search an index runs
        # for it, with the indexed column on either side of its operator.
        idl, nidx, idx_errors = attach_index_search(idl, SQL_SRC)
        if idx_errors:
            raise ValueError("index searches that do not resolve to one operator each:\n  " + "\n  ".join(idx_errors))
        print(f"      signatures stating their index search: {nidx}", file=sys.stderr)
        # Each signature an operator takes states it and its commutator, which name the
        # member of an operation onto its right operand (object_model's reflected members).
        idl, nops = attach_operators(idl, SQL_SRC)
        print(f"      signatures stating their operator: {nops}", file=sys.stderr)
        # The same map names each position or topological operator once per class
        # (setLeft … stboxLeft, setOverlaps … stboxOverlaps): derive those names from
        # its @sqlfn/@sqlop tags.
        idl = attach_position_names(idl)
        pn = idl.get("portableAliases", {}).get("positionNames", {})
        print(
            f"      Derived {sum(len(c) for c in pn.values())} position SQL "
            f"name(s) by class for {len(pn)} position or topological operator(s) "
            f"(positionNames)",
            file=sys.stderr,
        )

        # A PG wrapper can BIND a MEOS input to a fixed literal instead of exposing
        # it as a SQL argument (valueAtTimestamp hides `strict=true`). Capture those
        # bound literals from the wrapper body as `shape.boundArgs`, the input-side
        # sibling of `shape.outParams`, so a binding emits the literal it can no
        # longer read off the (narrower) SQL signature. A function whose wrappers
        # bind different literals (one per operand order) carries them on each SQL
        # signature instead, and so does the literal a wrapper starts a local from when
        # it reads argument k only under `PG_NARGS() > k`: it is what a signature
        # stating at most k arguments passes. Needs `mdbC` and `sqlSignatures` (step 4).
        idl, nba, ba_drift = merge_boundargs(
            idl, MDB_SRC, extract_param_names(_doxy_root), sql_src=SQL_SRC, meos_src=MEOS_SRC
        )
        print(
            f"      Bound-literal args from PG wrappers (`shape.boundArgs` and per-signature `boundArgs`): {nba}",
            file=sys.stderr,
        )
        if ba_drift:
            print(
                f"      ⚠ {len(ba_drift)} wrapper call arg(s) unclassified "
                f"(neither caller arg, out-param, nor literal — inspect):",
                file=sys.stderr,
            )
            for fn, pn, reason in ba_drift:
                print(f"          {fn}({pn}) — {reason}", file=sys.stderr)
        # A wrapper can read its SQL arguments in an order other than the C parameters'
        # (`tgeogpointSeq` reads the interpolation before the bound inclusions, which
        # `tsequence_make` takes first): `shape.sqlArgParams`, or a signature's own where the
        # wrappers disagree, names the parameters in SQL argument order.
        idl, nsap = merge_sql_arg_params(idl, MDB_SRC, sql_src=SQL_SRC, meos_src=MEOS_SRC)
        print(f"      SQL argument orders other than the C order (`sqlArgParams`): {nsap}", file=sys.stderr)
        # A bound literal can name a macro of a header the parse does not read (the
        # installed headers carry none of temporal/temporal.h); its value comes from the
        # source headers, so the catalog states what every bound literal is.
        idl, nbv, bv_unresolved = resolve_bound_names(idl, SRC_ROOT / "meos" / "include")
        print(f"      Macro values of bound literal names: {nbv}", file=sys.stderr)
        if bv_unresolved:
            print(
                f"      ⚠ {len(bv_unresolved)} bound literal name(s) without a value: {', '.join(bv_unresolved)}",
                file=sys.stderr,
            )

    # Surface any forward-declared external ABI struct pointer in the API, so a
    # new one is classified explicitly instead of diverging per binding.
    unlisted = find_unlisted_foreign_structs(idl)
    if unlisted:
        print(
            f"      WARNING: unlisted external struct pointer(s) in the API: "
            f"{', '.join(unlisted)} — classify them explicitly so bindings "
            f"handle them uniformly",
            file=sys.stderr,
        )

    # State the codec of every class once the SQL signatures and the bound literals are
    # in: the reader and the writer of each SQL type a class serves in each encoding,
    # every trailing input by name with its value, and the parent of a subtype class
    # (TInstant) the object model states, which it reads and writes through.
    # A class whose codec contradicts itself stops the catalog.
    idl, codec_errors = state_type_encodings(idl, json.loads(OBJMODEL_PATH.read_text()))
    if codec_errors:
        raise ValueError("type encodings that contradict themselves:\n  " + "\n  ".join(codec_errors))
    # Each function's wire names the codec its classes now state.
    idl = restate_wire(idl)

    # State on each parameter and result SQL holds as `bytea`, as it does the statistics, the
    # function that reads it or writes it (#attach_serialized).
    idl, n_serialized, ser_errors = attach_serialized(idl)
    if ser_errors:
        raise ValueError("serialized values the catalog cannot place:\n  " + "\n  ".join(ser_errors))
    print(f"      functions whose SQL function takes or returns a serialized value: {n_serialized}", file=sys.stderr)

    # 6. Attach the temporal-covering descriptor (Parquet/Iceberg projection)
    print(f"      Attaching temporal covering from {COVERING_PATH}...", file=sys.stderr)
    idl = attach_temporal_covering(idl, COVERING_PATH)

    # Attach the text pair of each enumeration: the functions MEOS names from it that write
    # and read its values as text, so a binding passes them as the SQL functions do.
    idl, n_text = attach_enum_text(idl)
    print(
        f"      enumerations with a text pair: {n_text} "
        f"({', '.join(e['name'] for e in idl['enums'] if e.get('text'))})",
        file=sys.stderr,
    )

    # 7. Derive the explicit object model (class lattice + methods + error
    #    contract) from the implicit MEOS prefix convention.
    print(f"[7/7] Deriving object model from {OBJMODEL_PATH} (error scan: {MOBILITYDB_SRC})...", file=sys.stderr)
    idl = attach_object_model(idl, OBJMODEL_PATH, MOBILITYDB_SRC)
    idl, n_readable = attach_readable_names(idl)
    print(f"      ever, always and temporal members with a readable name: {n_readable}", file=sys.stderr)

    # Attach the base-to-collection type-relation registry (a base T to its set, span, span set
    # and temporal types), derived from the meos_catalog.c positional arrays. A binding projects
    # the concrete collection type of a value-domain result from this, never hard-coding it.
    idl = attach_type_relations(idl, MOBILITYDB_SRC)

    # Attach the temporal-type registry: per Temporal<T>, its base, its bounding box, the
    # MF-JSON type token asMFJSON writes for it, and the number/spatial/linear classes, all
    # read from meos_catalog.c and type_out.c. A surface that speaks MF-JSON projects the
    # token from here; carrying a per-type table of its own is a copy that goes stale the
    # moment a family is added.
    idl = attach_temporal_types(idl, MOBILITYDB_SRC)

    # State on each SQL signature the value a wrapper derives from its temporal type where
    # the call carries none, the interpolation `temptype_supports_linear(temptype) ? LINEAR :
    # STEP` of appendInstant and the sequence set constructors: it reads the classes the
    # temporal types above state.
    if MDB_SRC.exists():
        idl, ntd = attach_type_derived_args(idl, MDB_SRC, sql_src=SQL_SRC, meos_src=MEOS_SRC)
        print(f"      arguments a wrapper derives from the signature's temporal type: {ntd}", file=sys.stderr)
        # State what a wrapper passes for an argument a call leaves to its NULL default,
        # `maxdist` -1.0 of `tintSeqSetGaps(tint[], interval)`, on the signatures whose
        # CREATE FUNCTION is not STRICT.
        idl, nnd = attach_null_default_binds(idl, MDB_SRC, SQL_SRC, meos_src=MEOS_SRC)
        print(f"      arguments left to a NULL default a wrapper fills: {nnd}", file=sys.stderr)

    # Keep a SQL signature two public functions claim on the one whose C parameters it
    # fits, matched by type once the object model and the type relations state the C type
    # of each SQL type.
    idl, nclaims = attach_claims_fit(idl)
    print(f"      shared SQL signatures given up by a function they do not fit: {nclaims}", file=sys.stderr)

    # State on each SQL signature the name a Spark or Flink binding publishes where the
    # engine owns the PostgreSQL one (@altsqlfn), resolved through the type relations and
    # the startValue signatures above; a signature selecting no name or several stops the
    # catalog.
    if MEOS_SRC.exists() and MDB_SRC.exists() and SQL_SRC.exists():
        idl, nalt, alt_errors = attach_alt_sql_names(idl, MEOS_SRC, MDB_SRC, SQL_SRC)
        if alt_errors:
            raise ValueError(
                "SQL signatures whose @altsqlfn does not resolve to one name:\n  " + "\n  ".join(alt_errors)
            )
        print(f"      SQL signatures stating their alternative name: {nalt}", file=sys.stderr)

    # Name the C value feeding each column of every row a SQL signature returns, matched
    # by type once the object model and the type relations state the C type of each SQL
    # type; a row with a column nothing feeds stops the catalog.
    idl, nrows = attach_row_sources(idl)
    print(f"      SQL rows with every column's C source: {nrows}", file=sys.stderr)
    # State the layout a wrapper gives a returned SQL array beyond the C array, its NULL
    # elements and the length of its rows, read against the SQL signatures; a statement no
    # function takes stops the catalog.
    if SQL_SRC.exists():
        idl, narrays = attach_array_shapes(idl)
        print(f"      SQL arrays stating their layout: {narrays}", file=sys.stderr)
        # so every array a member's function fills beside the one it answers has a name
        check_named_arrays(idl)
        # and the C parameters a wrapper fills from a two-dimensional array it takes
        idl, ninputs = attach_input_shapes(idl)
        print(f"      SQL signatures stating the layout of an array they take: {ninputs}", file=sys.stderr)
        # and the signature a @sqlfn's C declaration gives when MobilityDB creates no SQL
        # function of the name
        idl, ndeclared = attach_declared_signatures(idl)
        print(f"      SQL signatures read from the C declaration: {ndeclared}", file=sys.stderr)

    # State each SQL function composed over the functions of another type, its casts,
    # call and restore named by MEOS function, read from the deployed SQL bodies and
    # resolved through the signatures above; a step no public MEOS function takes
    # stops the catalog.
    if SQL_SRC.exists():
        idl, ncomp = attach_compositions(idl, SQL_SRC)
        print(f"      SQL compositions over another type's functions: {ncomp}", file=sys.stderr)
        # A C wrapper casting an argument before its call states a composition too:
        # PostgreSQL keeps the wrapper for its planner support function.
        if MEOS_SRC.exists() and MDB_SRC.exists():
            idl, nwcomp = attach_wrapper_compositions(idl, MDB_SRC, SQL_SRC, MEOS_SRC)
            print(f"      C wrapper compositions through a public cast: {nwcomp}", file=sys.stderr)
            print(f"      operators over fewer classes for them: {narrow_operators(idl)}", file=sys.stderr)

    # State each SQL aggregate: its arguments, its result type and the SQL and MEOS
    # function of each of its roles, read from the deployed CREATE AGGREGATE statements
    # and resolved through the signatures above, so a binding builds an aggregate from
    # MEOS functions as it builds a composition.
    if SQL_SRC.exists():
        idl, nagg_sql = attach_aggregates(idl, SQL_SRC)
        print(f"      SQL aggregates: {nagg_sql}", file=sys.stderr)
        # The name DuckDB, Spark and Flink call an aggregate by where a function holds its
        # PostgreSQL name, stated by @altsqlfn on its transition wrapper; a wrapper whose
        # @altsqlfn does not pair with its @sqlaggfn stops the catalog.
        if MDB_SRC.exists():
            idl, nagg_alt, agg_alt_errors = attach_aggregate_alt_sql_names(idl, MDB_SRC)
            if agg_alt_errors:
                raise ValueError(
                    "SQL aggregates whose @altsqlfn does not resolve to one name:\n  " + "\n  ".join(agg_alt_errors)
                )
            print(f"      SQL aggregates stating their alternative name: {nagg_alt}", file=sys.stderr)

    # Mark the signatures of the four functions a type's CREATE TYPE binds (input, output,
    # receive, send), which every engine reaches through its portable reader or writer, so a
    # binding registers none of them and holds no rule of its own for telling one.
    idl, n_support = attach_type_support(idl)
    print(
        f"      type support signatures: {', '.join(f'{n} {role}' for role, n in n_support.items())}", file=sys.stderr
    )

    # Stamp the MobilityDB source commit so the catalog is SELF-DESCRIBING about its freshness:
    # a consumer proves it is current by comparing sourceCommit to live upstream master, never by
    # inspecting whatever directory a vendored copy sits in. None when the source is not a git
    # checkout (freshness then unprovable — the consumer's correct safe default).
    idl["sourceCommit"] = _source_commit()
    print(f"      sourceCommit = {idl['sourceCommit'] or '(source not a git checkout — unstamped)'}", file=sys.stderr)

    # Publish the optional families MobilityDB's `ALL=ON` build enables, read from its own
    # `if(ALL) foreach` list. Every consumer of a family — the `family` field's own vocabulary,
    # the family tests, a binding gating its build — reads this rather than restating the list,
    # so a family added to MobilityDB reaches all of them without an edit anywhere downstream.
    idl["families"] = list(all_families())
    print(f"      families = {', '.join(idl['families'])}", file=sys.stderr)

    idl = strip_call_literals(idl)
    # State how a binding carries each SQL type: the C type it stands for, the codec it crosses
    # an engine in and the memory image it keeps, read off the signatures as they are written,
    # so every engine binding reads one answer instead of deriving its own.
    idl = attach_sql_types(idl)
    print(
        f"      SQL types a binding carries: {len(idl['sqlTypes'])} "
        f"({sum('codec' in e for e in idl['sqlTypes'].values())} through a codec)",
        file=sys.stderr,
    )
    # State every cast MobilityDB declares and the public MEOS function it calls, so an
    # engine binding registers the casts of the SQL surface instead of writing them by hand.
    if SQL_SRC.exists():
        idl, ncast, ncastfn = attach_sql_casts(idl, SQL_SRC, MEOS_SRC)
        print(f"      SQL casts: {ncast} ({ncastfn} through a public MEOS function)", file=sys.stderr)
    idl_path = OUTPUT_DIR / "meos-idl.json"
    with open(idl_path, "w") as f:
        json.dump(idl, f, indent=2)
    print(f"      → {idl_path} written", file=sys.stderr)

    pa = idl.get("portableAliases", {}).get("count", 0)
    npos = len(idl.get("portableAliases", {}).get("byPositionOperator", {}))
    cov = idl.get("temporalCovering", {}).get("count", 0)
    exposable = idl.get("enrichment", {}).get("exposableFunctions", 0)
    om = idl.get("objectModel", {}).get("summary", {})
    print(
        f"\nDone: {len(idl['functions'])} functions "
        f"({exposable} stateless-exposable), "
        f"{len(idl['structs'])} structs, "
        f"{len(idl['enums'])} enums, "
        f"{len(idl.get('macros', []))} macros, "
        f"{pa} portable bare-name aliases, "
        f"{npos} position operators, "
        f"{cov} temporal covering types",
        file=sys.stderr,
    )
    if om:
        print(
            f"      object model: {om['classesWithMethods']} classes, "
            f"{om['functionsClassified']}/{om['functionsTotal']} functions "
            f"classified ({om['coveragePct']}%), "
            f"errors: {om['errorStatus']}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
