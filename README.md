# MEOS-API

**MEOS-API** is the machine-readable description of the [MEOS](https://github.com/MobilityDB/MEOS) C library's public API. It is a JSON catalog — `meos-idl.json` — that lists every function, structure, and enum that MEOS exposes, with the type signatures, ownership rules, and documentation strings.

This catalog is the foundation for generating language bindings (Python, Java, Go, Rust, and .NET/C#), building documentation, or powering any tooling that needs to understand the MEOS API without re-parsing C headers. See [Ecosystem](#ecosystem) for the projects that build on it.

## Table of contents

- [Ecosystem](#ecosystem)
- [How it works](#how-it-works)
- [Getting started](#getting-started)
- [Output format](#output-format)
- [Service-projection metadata](#service-projection-metadata)
- [Adding metadata](#adding-metadata)
- [Portable bare-name dialect](#portable-bare-name-dialect)
- [OpenAPI generation](#openapi-generation)
- [MCP generation](#mcp-generation)
- [The object model](#the-object-model)
- [Runtime server](#runtime-server)

## Ecosystem

MEOS is the common computational substrate of the MobilityDB ecosystem. This
catalog is the language-independent contract that the projects below consume —
directly against the MEOS C library or by code-generating from `meos-idl.json`.
The full ecosystem (including visualization and tooling) lives at
[github.com/MobilityDB](https://github.com/MobilityDB).

### Engine

| Project | Description |
|---|---|
| [MEOS](https://github.com/MobilityDB/MEOS) | Mobility Engine Open Source — the core C library this catalog describes |
| [MobilityDB](https://github.com/MobilityDB/MobilityDB) | PostgreSQL / PostGIS extension for spatiotemporal trajectory data |
| [MobilityDuck](https://github.com/MobilityDB/MobilityDuck) | DuckDB extension for temporal and spatiotemporal data |

### Language bindings

| Project | Language |
|---|---|
| [PyMEOS](https://github.com/MobilityDB/PyMEOS) (via [PyMEOS-CFFI](https://github.com/MobilityDB/PyMEOS-CFFI)) | Python |
| [JMEOS](https://github.com/MobilityDB/JMEOS) | Java |
| [GoMEOS](https://github.com/MobilityDB/GoMEOS) | Go |
| [meos-rs](https://github.com/MobilityDB/meos-rs) | Rust |
| [MEOS.NET](https://github.com/MobilityDB/MEOS.NET) | .NET / C# |
| [MEOS.js](https://github.com/MobilityDB/MEOS.js) | JavaScript (WebAssembly / Node.js) |
| [MEOS.jl](https://github.com/MobilityDB/MEOS.jl) | Julia |

### Analytics & services

| Project | Description |
|---|---|
| [MobilitySpark](https://github.com/MobilityDB/MobilitySpark) | Trajectory data platform on Spark-SQL |
| [MobilityAPI](https://github.com/MobilityDB/MobilityAPI) | HTTP server implementing the OGC API – Moving Features standard |

### Catalog projections

Beyond binding code-generation, the enriched catalog is projected into
service contracts generated from the same model:

| Projection | Description |
|---|---|
| OpenAPI 3.1 contract | A language-agnostic HTTP contract for the MEOS value algebra |
| Model Context Protocol (MCP) tool manifest | One MCP tool per stateless-exposable function, so LLMs/agents can call the MEOS spatiotemporal algebra directly |
| Contract-driven runtime server | An HTTP server with a pluggable MEOS engine, driven by the generated contract |

## How it works

The pipeline runs as a chain of stages:

1. **Parser** — scans the MEOS `.h` header files using libclang and extracts every function signature, struct, and enum into structured JSON; a recovery pass restores the PG-vendored C types (`bool`, `int64`, `Timestamp(Tz)`, `H3Index`) that the preprocessor collapses to `int`.
2. **Reconcile** — restores opaque types the PostgreSQL stub headers `#define` to `int` (`Interval`, `text`, …) from the header source, so they are not mistaken for `int *` out-parameters.
3. **Enrich** — derives the service-projection metadata (`category` / `typeEncodings` / `network` / `wire`).
4. **Merger** — applies manual annotations from `meta/meos-meta.json` (documentation, overrides) on top.
5. **Portable aliases** — attaches the canonical portable bare-name mapping from `meta/portable-aliases.json`. See [Portable bare-name dialect](#portable-bare-name-dialect).
6. **Object model** — makes the *implicit* MEOS class hierarchy explicit: it derives the class lattice and assigns every function to the class it is a method of, from the canonical mapping in `meta/object-model.json`. See [The object model](#the-object-model).

## Getting started

### Prerequisites

- **Python 3.10** or later
- **Git** (to fetch the MobilityDB headers)

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Fetch the MEOS headers

This step downloads the MEOS and PostgreSQL headers directly from the MobilityDB GitHub repository. You only need to run it once.

```bash
python setup.py
```

To pin to a specific version:

```bash
python setup.py --branch v1.2.0
```

### 3. Generate the catalog

```bash
python run.py
```

The result is written to `output/meos-idl.json`.

You can also point the tool at a different headers directory:

```bash
python run.py /path/to/custom/include
```

The object-model step also derives the per-function error contract by
scanning the MobilityDB C sources (`_mobilitydb/meos/src`, fetched by
`setup.py`).

## Output format

`meos-idl.json` states the C surface in the top-level arrays `functions`,
`structs`, `enums`, `macros`, `callbacks` and `typedefs`; every name a type
spelling in them uses is stated by one of them or is a C type
([docs/enrichment.md](docs/enrichment.md), *Canonical spellings*).

A typical function entry looks like this:

```json
{
  "name": "tpointseq_make",
  "file": "meos.h",
  "include": "meos.h",
  "returnType": { "c": "TSequence *", "canonical": "TSequence *" },
  "params": [
    { "name": "instants", "cType": "TInstant **", "canonical": "TInstant **" },
    { "name": "count",    "cType": "int",          "canonical": "int" }
  ],
  "ownership": "caller",
  "nullable": true,
  "doc": "Creates a temporal point sequence from an array of instants."
}
```

A parameter whose array may hold `NULL` elements states `"nullableElements": true`, read
from the `@nullable_elements` tag of its Doxygen entry; a binding refuses a `NULL` element
of every other array.

`file` names the declaring header and `include` its path under the parsed include
directory, which for the installed headers is the path a binding `#include`s it by
(`pointcloud/pgsql_compat.h` for a header MobilityDB installs in a subdirectory).
Every function, struct, enum, callback and parsed macro states both; a macro read
from the source headers for its value alone (`atfunc: REST_AT`) states `file` only.

## Service-projection metadata

C headers describe *signatures*; they do not say what a function **is**, how an
opaque type crosses the wire, or whether an operation can be served
*statelessly*. A second pass (`parser/enrich.py`) derives that — the metadata a
service generator (OpenAPI, MCP, gRPC, …) needs to project MEOS onto a network
API. It runs **before** the merge, so every derived field is overridable from
`meta/meos-meta.json`.

Each function gains a `category`, a `network` verdict, and a `wire` mapping:

```json
{
  "name": "temporal_eq",
  "returnType": { "c": "bool", "canonical": "bool" },
  "params": [ { "name": "temp1", "canonical": "const Temporal *" },
              { "name": "temp2", "canonical": "const Temporal *" } ],
  "category": "predicate",
  "network": { "exposable": true, "method": "POST", "reason": null },
  "wire": {
    "params": [
      { "name": "temp1", "kind": "serialized", "cType": "const struct Temporal *",
        "decode": "temporal_from_hexwkb", "encodings": ["ewkt","hexewkb","hexwkb","mfjson","text"] },
      { "name": "temp2", "kind": "serialized", "cType": "const struct Temporal *",
        "decode": "temporal_from_hexwkb", "encodings": ["ewkt","hexewkb","hexwkb","mfjson","text"] }
    ],
    "result": { "kind": "json", "json": "integer" }
  }
}
```

(A slot's `canonical` states its type as MEOS declares it, `bool` and
`const Temporal *` here; [docs/enrichment.md](docs/enrichment.md) states the rule.)

```text
Live coverage (MobilityDB master): 2161 public + 511 internal functions.
The service projects the public user API; internal (meos_internal*.h,
Datum-generic) is policy-excluded.
  1963 / 2161 = 91% of the public API stateless-exposable (verified).
```

The catalog also gains a top-level `typeEncodings` map (opaque type → its
in/out functions) and an `enrichment` summary (category counts, exposable
count) for coverage tracking. Non-exposable functions carry a precise
`reason` (`array-or-out-param:…`, `no-encoder:…`, `lifecycle`, `index`, …) so
generators can report exactly what they can and cannot emit.

See [`docs/enrichment.md`](docs/enrichment.md) for the full contract and
[`tests/test_enrich.py`](tests/test_enrich.py) for worked examples on real
MEOS signatures (run: `python3 tests/test_enrich.py`).

In addition, `meos-idl.json` carries an `objectModel` block: the explicit
class lattice (`classes`, `lattice`), the reverse index assigning each
function to the class it is a method of (`functionToClass`), the
closed-algebra companion hierarchies (`companions`), the error contract
(`errors`), and the irregularity worklist (`corrections`).

## Optional type families

`meos-idl.json` carries a top-level `families` list — the optional type
families MobilityDB's `-DALL=ON` build enables — and every record's `family`
field takes its value from it (or `CORE`). The list is read from MobilityDB's
own `if(ALL) foreach(_family ...)` block in its top-level `CMakeLists.txt`,
which is the ecosystem's single source of truth for which families exist.

**A binding reads `families`; it never restates the list.** A family lives in
`meos/src/<family>/` and is fronted by the public header `meos_<family>.h`,
both spelled from the token, so a family added to MobilityDB reaches the
catalog, the `family` classification and every consumer that gates on it
without an edit anywhere downstream. A written-down copy goes short at the
next family and silently classifies that family's whole surface as `CORE`.

## Adding metadata

Manual annotations (additional documentation, deprecation flags, etc.) live in `meta/meos-meta.json`. Ownership is not one of them: `parser/ownership.py` reads it from MEOS (a `const` pointer result is `"borrowed"`, any other `"caller"`; the `@freed` tag of a `@param` entry names the argument a call frees and the releaser of its type, `releasedBy`; `@param[in,out]` makes a parameter `"replaced"` or `"mutated"`; `@freed{expand}` names the `bool` parameter a call takes the argument over on, `ownershipWhen`; an output parameter answering one value through a `T **` is `"caller"`, with the `release` of that value). The merger applies them on top of the libclang-parsed structure when generating the final catalog — including any field derived by the service-projection pass (e.g. correcting a `category` or forcing `network.exposable`).

## Portable bare-name dialect

`meta/portable-aliases.json` is the **single codegen source of truth**
(RFC #920) for the canonical portable bare-name dialect — the operator →
bare-name mapping that MobilityDB now registers natively (PR #1075). The
pipeline folds it into the catalog as `portableAliases` (with `byOperator`
/ `byBareName` lookups), so **every binding/engine generates the identical
bare names** and a user learns one reference and assumes the rest. A
position or a topological operator has one name per class instead
(`setLeft` … `stboxLeft`, `setOverlaps` … `stboxOverlaps`), which the catalog
derives from the `@sqlfn` tags as `positionNames`.

It is curated canonical data, kept verbatim (only bijective lookups are
derived — no C-symbol guessing; upstream aliases reuse each operator's own
backing function, equivalence by construction). The mapping is
type-agnostic and applies to **every** temporal type family —
`temporal`, `geo`, `cbuffer`, `npoint`, `pose`, `rgeo` are all in scope and
must not be excluded from any parity headline. `python tools/portable_parity.py`
audits it against the catalog, flagging every operator no catalog family backs
(no guessing). See [`docs/portable-aliases.md`](docs/portable-aliases.md).

## Index searches

Every boolean SQL signature an index over boxes can answer states the MEOS
`IndexSearchOp` that answers it, with the indexed column on either side of its
operator: `indexSearch: {columnLeft, columnRight}`, read from the operator each
value's doc comment names and the operator's `CREATE OPERATOR` declaration.
`columnRight` is null for an operator declaring no commutator, where an engine
scans. See [`docs/index-search.md`](docs/index-search.md).

## The number of rows of a table function

A function whose SQL function returns rows states in `rowsFunction` the MEOS
function that finds these rows without building them, read from the tag
`@csqlrows` of its doc comment: `rowsFunction: temporal_occurrence_origins` on
`temporal_occurrences`. That function takes the input arguments of the other, in
their order, and answers a set with one value per row, `NULL` when there is no
row. An engine that plans a query with constant arguments calls it to count the
rows; a binding that is not a query engine needs no count, since the function
answers its rows with their number. A tag naming no public function of these
arguments and this result stops the catalog.

## Values SQL holds as bytes

The statistics have no SQL type: an SQL function takes and returns them as the
`bytea` a pair of MEOS functions writes and reads. Each such parameter states
the function that reads it, and each such result the one that writes it, with
the function that releases the value, which holds allocations of its own:
`bytes: {decoder: geo_stats_deserialize, free: geo_stats_free}` on the `stats`
of `geo_stats_sel` and `bytes: {encoder: geo_stats_serialize, free:
geo_stats_free}` on the result of `geo_stats_finalfn`.
The pair belongs to the function and not to the class, since the statistics of
geometries and those of temporal values are one class whose two readers refuse
each other's bytes. A binding that is not a query engine holds the value itself
and needs neither. A signature that does not say which value is a `bytea` stops
the catalog.

## Alternative SQL names

Every SQL signature whose wrapper states `@altsqlfn` carries the name a Spark or
Flink binding publishes where the engine owns the PostgreSQL one:
`altSqlName: floatRound` on `round(tfloat, integer)`. A wrapper with several
`@sqlfn` names pairs each with the alternative name in its position; one listing
several alternative names under one `@sqlfn` name gives each signature the name
whose prefix names the base type of its first argument, a temporal type's base
being the value its `startValue` returns, so `trgeometry`, a reference geometry
and a temporal pose, takes `geoRound`. A signature selecting no name or several
stops the catalog. See [`parser/altsqlfn.py`](parser/altsqlfn.py).

Every member of the object model named for an ever, always or temporal comparison
or spatial relationship carries the name spelling its reading out, which a
programming-language binding offers beside the member's own name:
`readableName: everLessThan` on `eLessThan`, `alwaysIntersects` on `aIntersects`,
`temporalDwithin` on `tDwithin`. `e` reads ever, `a` always and `t` temporal, as
chapter 18 of the manual states; a `t` name reads temporal only when the object
model also holds its ever or always twin, so `tAdd` and `tDistance`, whose `t` is
the family of the value, carry none. See [`parser/readable.py`](parser/readable.py).

## Type support functions

Every SQL signature a type's `CREATE TYPE` binds as its input, output, receive or
send function states that role: `typeSupport: input` on `intset_in(cstring)`,
`typeSupport: send` on `temporal_send(tint)`. A signature is marked when its name
is `<stem>_in`, `<stem>_out`, `<stem>_recv` or `<stem>_send` and its signature is
the one PostgreSQL requires of that role, the stem being the type or a class whose
temporal types include it in the object model's lattice. No engine calls these
functions by name: each reaches the same MEOS function through its portable reader
or writer (`<type>FromText` and `asText`, `<type>FromBinary` and `asBinary`), so a
binding registers no marked signature. See [`parser/typesupport.py`](parser/typesupport.py).

## Aggregate support functions

Every SQL signature an aggregate names as its transition, combine, final, serialize
or deserialize function states that role: `aggregateSupport: transition` on
`tCountTransition(internal, tint)`, `aggregateSupport: final` on
`tCountFinal(internal, tint)`. The marks are read from the roles of `aggregates`,
each resolved by name and argument types as PostgreSQL resolves it. A query never
calls these functions: an engine builds each aggregate from the MEOS functions its
`aggregates` entry names, so a binding registers no marked signature. See
[`parser/aggregates.py`](parser/aggregates.py).

## SQL types a binding carries

`sqlTypes` states, for every SQL type a value of the SQL surface has, how an engine
binding carries it, so MobilityFlink, MobilitySpark, MobilityNebula and MobilityDuck
carry each type the same way without deriving it again:

- `cType`: the C type the SQL type stands for, read off the signatures that pair it
  with a single C value (`tfloat`: `Temporal`, `tstzspan`: `Span`), and `byValue` for
  one passed by value behind its typedef (`h3index`: `H3Index`).
- `codec`: the form a value crosses an engine in, `kind` `bytes` (the byte codec of
  the C type), `wkb` (its hex WKB, the extended one where the C type states it, which
  keeps the SRID: `geometry` is written by `geo_as_hexewkb`) or `text`, with its
  `decoder`, `encoder` and the trailing inputs each takes by name.
- `image`: the copy and the size of the block the C type is laid in, for a type
  carried through a codec and not by value.

- `element`, on a SQL scalar whose array a signature passes or answers: the C type an
  element of the array is laid in (`integer[]` an `int` array, `text[]` a `text *` array)
  and its text codec, the core reader and writer MEOS has for it (`int32_in` and
  `int32_out`, `float8_out` with its `maxdd`), so a binding reads and writes the array
  element by element.

Every function named is public. See [`parser/sqltypes.py`](parser/sqltypes.py).

## SQL casts a binding registers

`sqlCasts` states every cast MobilityDB declares with `CREATE CAST`, in the order of
their source and target types, so an engine binding registers the casts of the SQL
surface from the catalog:

- `source` and `target`: the two SQL types (`tfloat` and `tint`).
- `context`: `implicit`, `assignment` or `explicit`, the context PostgreSQL applies
  the cast in.
- `sqlFunction`: the SQL function of `WITH FUNCTION`, its `name` and `args`; a cast
  `WITHOUT FUNCTION` states `binary` instead (`quadbin` to `bigint`).
- `typmod`: on a cast whose function takes the type modifier after the value
  (`tgeompoint(tgeompoint, integer)`), which only a PostgreSQL column carries.
- `function`: the public MEOS function the SQL function calls, the one whose C wrapper
  is the SQL function's and one of whose signatures takes its arguments
  (`tfloat_to_tint`); a generic wrapper serving several functions is told apart by the
  signature (`set(integer)` calls `int_to_set`). A cast over a type MEOS does not have
  (`int4range`, `numeric`) has none.

See [`parser/sqlcasts.py`](parser/sqlcasts.py).

## OpenAPI generation

The enriched catalog (the `network` / `wire` / `typeEncodings` produced by the
service-projection pass) can be projected onto an **OpenAPI 3.1** contract —
this is the concrete "OpenAPI is a projection of MEOS-API" step:

```bash
python run.py                 # produce the enriched catalog
python generate_openapi.py    # output/meos-idl.json -> output/meos-openapi.json
```

Every *stateless-exposable* MEOS function becomes one RPC-style
`POST /{function}` operation (≈ an OGC API – Processes "process"); opaque
values cross the wire as strings carried in their `typeEncodings`
(text / MF-JSON / HexWKB), surfaced as reusable component schemas. `x-meos-*`
extensions carry the decode/encode function names and category so a
downstream server or MCP generator can consume the same document.

Against the live MobilityDB `master` catalog this yields **1952 operations**
(90% of the public API; internal `meos_internal*.h` policy-excluded),
including array-of-string params for builders. The generator is pure
`dict` → `dict` (no libclang,
no MEOS runtime); see [`docs/openapi.md`](docs/openapi.md) for the projection
rules, `x-meos-*` extensions, and roadmap (OGC API, MCP, runtime server), and
[`tests/test_openapi.py`](tests/test_openapi.py) for worked examples
(`python3 tests/test_openapi.py`).

## MCP generation

The enriched catalog also projects onto a **Model Context Protocol (MCP)**
tool manifest, so an LLM/agent can call the MEOS value algebra directly:

```bash
python run.py                 # produce the enriched catalog
python generate_mcp.py        # output/meos-idl.json -> output/meos-mcp.json
```

Every *stateless-exposable* MEOS function becomes one MCP tool with a
**self-contained** JSON Schema (2020-12) — enums and opaque-type schemas are
inlined, since MCP clients don't resolve external `$ref`s. Spatiotemporal
values are passed as serialized strings (text/WKT, MF-JSON, HexWKB);
`annotations` mark the tools read-only/idempotent; `x-meos.{decode,encode}`
give a runtime everything it needs to dispatch a call.

Against the live MobilityDB `master` catalog this yields one MCP tool per
stateless-exposable function (internal `meos_internal*.h` policy-excluded),
array params rendered as JSON arrays.
Pure `dict` → `dict` (no libclang, no MEOS runtime); see
[`docs/mcp.md`](docs/mcp.md) for the projection rules and roadmap, and
[`tests/test_mcp.py`](tests/test_mcp.py) for worked examples
(`python3 tests/test_mcp.py`).

## The object model

MEOS is C — it has no classes. The object model is encoded by convention
in the `Temporal`/`TInstant`/`TSequence`/`TSequenceSet` struct family (the
template axis), the `temptype` discriminator whose base type is the
missing template parameter (the type-family axis), and the function-name
prefixes that bind a function to the class it is a method of
(`temporal_*` = the late-bound superclass; `tnumber_*`/`tspatial_*`/
`tpoint_*`/`tgeo_*` = abstract families; `tbool_*`/`tint_*`/… = exact
types). `meta/object-model.json` makes that lattice explicit so every
binding/engine derives the **same** classes and methods from one mapping.

See [docs/object-model.md](docs/object-model.md) for the full
specification, the closed-algebra companion hierarchies, the error
contract, the parity audit, and the irregularity worklist.

## Runtime server

The same enriched catalog also drives a runtime HTTP server — the projection
that **executes** rather than just describes:

```bash
python run.py                                 # produce the enriched catalog
python serve.py                               # 127.0.0.1:8080 (StubEngine)
MEOS_LIBRARY_PATH=/path/libmeos.so python serve.py   # real engine
```

Each *stateless-exposable* function is served as `POST /{function}`:
validate the JSON body, `decode` each serialized string to an opaque handle,
`invoke` the function, `encode` the result, reply `{"result": …}` (`204`
void, `400 {"error","code"}` on failure). All MEOS work sits behind a
pluggable `Engine`: `CtypesEngine` (`dlopen` a built `libmeos`, every opaque
value an anonymous `void *`) or `StubEngine` (no build needed; routing and
validation still work).

Built from the live MobilityDB `master` catalog this is **1963 operations**
(91% of the public API; internal `meos_internal*.h` policy-excluded);
generation, routing, validation and dispatch are exercised end-to-end over
real HTTP (`tests/test_server.py`), and the full stack is validated against
an installed `/usr/local/lib/libmeos.so` — `POST /temporal_copy` →
`200 {"result":"{t@…, f@…}"}` (decode → invoke → `temporal_out(maxdd=15)`),
`floatset_value_n` n=2 → `2.5` via a byref out-parameter, a malformed body
→ `400` with the real MEOS message, and the server survives it
(`tests/test_engine_integration.py`, skipped unless `MEOS_LIBRARY_PATH` is
set). See [`docs/server.md`](docs/server.md). Stdlib only (`http.server`);
no new dependencies.
