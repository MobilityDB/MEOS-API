# The MEOS object model

`meta/object-model.json` is the **single codegen source of truth** for the
class hierarchy implicit in MEOS. The pipeline folds it into
`meos-idl.json` as `objectModel`. Every binding/engine (PyMEOS, JMEOS,
MEOS.NET, MobilityDuck, MobilitySpark, …) derives the **identical**
classes and methods from this one mapping, so the OO surface is no longer
re-curated by hand in each repo.

## Why

MEOS is C: it has no classes. The object model is encoded by *convention*
in three places:

1. **The template axis** — the `Temporal` / `TInstant` / `TSequence` /
   `TSequenceSet` struct family, discriminated by the `subtype` field.
2. **The type-family axis** — the `temptype` discriminator. Its *base
   type* (e.g. `T_TFLOAT` → `T_FLOAT8`) is the missing template
   parameter; this is the inheritance lattice.
3. **The method binding** — a function's name prefix says which class it
   is a method of: `temporal_*` is the late-bound **superclass** (every
   temporal type), `tnumber_*`/`tspatial_*`/`tpoint_*`/`tgeo_*` are the
   abstract families, `tbool_*`/`tint_*`/`tfloat_*`/… are the exact leaf
   types, `tinstant_*`/`tsequence_*`/`tsequenceset_*` are the template
   subtypes.

Every binding projects its classes from this model: PyMEOS generates its
whole temporal lattice from `objectModel`.

## The lattice

Single-inheritance tree. The base type is the missing template parameter;
the geometry/geodetic distinction is a **trait** axis, not a parent (so
there is no diamond):

The spatial subtree follows the authoritative MobilityDB manual
(Ch. 7 Figure 7.1): `TGeo` is the broad parent of every PostGIS-derived
type; `TPoint` is an API-level intermediate under `TGeo` (see
[Manual reconciliation](#manual-reconciliation)).

```
Temporal                       temporal_type      (the late-bound superclass)
├─ TAlpha                      talpha_type        {tbool, ttext}
│  ├─ TBool                                       base BOOL
│  └─ TText                                       base TEXT
├─ TNumber                     tnumber_type       {tint, tfloat}
│  ├─ TInt                                        base INT4
│  └─ TFloat                                      base FLOAT8
└─ TSpatial                    tspatial_type
   ├─ TGeo                     tgeo_type_all      (PostGIS-derived; manual)
   │  ├─ TPoint                tpoint_type        {tgeompoint, tgeogpoint}
   │  │  ├─ TGeomPoint                             base GEOMETRY  ·geometryBased
   │  │  └─ TGeogPoint                             base GEOGRAPHY ·geodetic
   │  ├─ TGeometry                                 base GEOMETRY  ·geometryBased
   │  └─ TGeography                                base GEOGRAPHY ·geodetic
   ├─ TCBuffer                                     base CBUFFER  (#if CBUFFER)
   ├─ TNPoint                                      base NPOINT   (#if NPOINT)
   ├─ TPose                                        base POSE     (#if POSE)
   └─ TRGeometry                                   base POSE     (#if RGEO)
```

A **concrete class** is the product *leaf × subtype* — `TFloatSeq`,
`TGeomPointInst`, `TRGeometrySeqSet`. Methods of a node are inherited by
all descendants; `objectModel.lattice` carries the derived
`children`/`ancestors`/`depth` so consumers can expand the effective
method set per concrete class.

`cbuffer`, `npoint`, `pose`, `rgeo` are **full leaf classes and in
scope** — never deferred. `trgeometry` is the user-facing name; internal
functions keep the `trgeo_` prefix and are **not** normalized.

## Manual reconciliation

The MobilityDB manual (Ch. 7, *Temporal Geometry Types*, Figure 7.1
"Hierarchy of spatiotemporal types", source `doc/images/tspatial.svg`) is
the **authoritative conceptual model** for the spatial subtree. The model
reconciles to it exactly, with one documented difference:

- The figure is **partial** — spatial-only; it omits the `Temporal` root
  and the whole `TAlpha`/`TNumber` subtree (`OM-M6`). This model is the
  complete superset.
- The figure makes **`TGeo` the broad parent** of `TGeometry`,
  `TGeography`, `TGeomPoint`, `TGeogPoint` ("TGeo and its subtypes …
  derived from the PostGIS types geometry and geography"). The model uses
  the broad C predicate `tgeo_type_all` for `TGeo` class membership;
  the narrow `tgeo_type()` (and the point-rejecting `tgeo_*` functions)
  is the real irregularity, sharpened in `OM-M1`.
- The figure draws no `TPoint` node, but the C API has `tpoint_type()`
  and a 25-function `tpoint_*` family that must bind to a class. The
  model inserts **`TPoint` as an API-level abstract under `TGeo`** — the
  single, documented addition (`OM-M6`).
- `tpcpoint`/`tpcpatch` (temporal point-cloud point/patch) are absent
  from both master MEOS and Figure 7.1 (`OM-M7`); they are out of the
  drift-gated source of truth and derived automatically once MEOS
  defines them — never fabricated.
- The class of a type is named as MEOS names it: each row of
  `MEOS_TYPE_NAMES` in `meos_catalog.c` holds the name of the type and its
  CamelCase name, `[T_TNPOINT] = { "tnpoint", "TNPoint" }`, in which each
  capital starts one word (`TRGeometry`, `TPCBox`, `BigIntSpanSet`) and a
  type an outside project owns keeps its spelling (`Jsonb`, `Quadbin`).
  `check_class_names` raises on a leaf named otherwise. An abstract class
  (`TGeo`, `TNumber`) is the model's own. C prefixes (`tnpoint_`,
  `tcbuffer_`, `trgeo_`) are unchanged.

`tests/test_object_model.py::ModelFileTests::test_matches_manual_figure_7_1`
gates this: the model's spatial node set must equal the figure's nodes
plus `TPoint`, with the figure's parent edges intact — so the
reconciliation cannot silently regress.

## Closed algebra: companion hierarchies

MEOS is a closed algebra: temporal operations return and consume spans,
sets and boxes (`tnumber_to_span` → a `Span`, `temporal_time` → a
`TsTzSpanSet`, `tnumber_to_tbox` → `TBox`). The methods cannot be typed
without these, so `objectModel.companions` carries three parallel
hierarchies — `Box` (`TBox`, `STBox`, `TPCBox`), `Collection`
(`Set`/`Span`/`SpanSet` with the concrete int/bigint/float/text/date/
tstz/geo/… leaves) and `Value` — and `objectModel.algebra` records which
companion a temporal family yields.

`Value` holds the values a method names: `Text`, `Jsonb`, `JsonPath`, `Geo` over
`Geometry` and `Geography` (both a `GSERIALIZED`, parented exactly as
`TGeo` parents `TGeometry` and `TGeography`), `CBuffer`, `NPoint`,
`NSegment`, `Pose`, `PoseChain`, `PCPoint`, `PCPatch` and `RaQuet`. A
base value crosses the MEOS boundary as a pointer unless
`basetype_byvalue()` names its type — which is why the DGGS cells, being
a `uint64`, need no class and the ten by-reference base types do.
`DriftGate::test_every_byreference_base_type_has_a_value_class` derives
that set from the two predicates and fails until each has a class, so a
base type MEOS adds reaches the model with no edit to the file.
`NSegment`, `RaQuet` and `JsonPath` are the MeosTypes no membership
predicate admits; the model states them, and the same gate states that it
does. `PCSchema`, `Raster`, `RTree`, `RTreeNNCursor`, `SPTree`, `SPNNCursor`,
`MeosArray`, `SkipList`, `SpanStats`, `TemporalStats` and `NDStats` go further: MEOS
registers them in no enum at all, and they say so with a null `temptype`
rather than by leaving the field out. To a binding a pointer to a struct
is one thing — an instance it holds and calls through — whether MEOS
publishes the struct's layout or forward-declares it, which is why they
sit here rather than in a hierarchy of their own; GoMEOS's own wrapper
table draws no such line either. A type the model's `scope` lists has no
class: `hostTypes` (`DateADT`, `TimeADT`, `TimeTzADT`, `Timestamp`,
`TimestampTz`, `Interval`) a binding holds as its language's own type, and
`outOfBindingScope` (`NumericData`, `BOX3D`, `GBOX`) no binding carries, so
`numeric_in`, `box3d_in` and their siblings belong to no class, and
`check_scope_classes` stops the catalog when a leaf's functions would make
one of them the C type of a class.

`Box` is covered the same way, from the `type_bboxtype` column of
`MEOS_RELTYPE_CATALOG`: it names the box each type stores, so its
distinct values are the box types a method answers, and
`DriftGate::test_every_bbox_type_has_a_companion_class` holds the
companions to them. `T_TSTZSPAN` among them is a `Collection` class, so
the gate reads every hierarchy rather than `Box` alone.

## Method assignment

`objectModel.functionToClass` maps every catalog function to the class it
is a method of, by **longest-prefix match** (so `tgeompoint_*` beats
`tgeo_*`, `tsequenceset_*` beats `tsequence_*`, and `tfloatinst_*`
resolves to the concrete `TFloatInst`). The assignment **reuses the
function itself** as the backing symbol — equivalence by construction, no
C-symbol guessing. A function with no prefix match (operator overloads,
`datum_*` base helpers, plumbing) is recorded honestly with
`class: null` and a reason — never force-fitted.

`objectModel.classes.<Class>.cType` names what the class's instances are a
pointer to, since a binding declares every wrapper in terms of it and
working it out per binding is what makes a class the binding cannot type
until it is edited. It is read from the signatures MEOS publishes: a
receiver-role method — accessor, predicate, conversion, restriction,
output — takes the value it is called on first, so the pointee of that
parameter names the type. A class holding constructors alone takes the
answer of the subtype it is a product of (`TFloatInst` → `TInstant`), and
any other its parent's, which is the same C type by construction. All 105
classes resolve one, over the 21 C types MEOS's own signatures name.

### Members answering their receiver's type

A C function on a template answers the template: `intspan_expand` returns a
`Span *` whichever span it expands. Its SQL signatures say more, since
`expand(intspan, integer)` answers an intspan and `expand(datespan, integer)` a
datespan. A method or operator called on a value carries `answersReceiver: true`
when every SQL signature answers the SQL type of its receiver, so a binding can
type the answer as the class it is called on (TypeScript's `this`) rather than
the template its C return type names. 666 entries carry it on the catalog of
MobilityDB 3ef02e46aa.

Where the answer is another template, each receiver gets its own instantiation:
`spanset_span` returns a `Span *`, and `span(intspanset)` answers an intspan,
`span(floatspanset)` a floatspan. Such an entry carries `returnInstantiations`,
one `{receiverClass, returnClass}` pair per distinct pair its SQL signatures
name, so a binding can narrow the answer in each receiver class
(`IntSpanSet.span` answers an IntSpan). An entry carrying `answersReceiver`
carries none, since that flag already states it. 650 entries carry it on the
catalog of MobilityDB 3ef02e46aa.

### Restrictions named after their SQL function

Chapter 18 of the MobilityDB manual names each operation once, and a method
takes that name, which each binding re-cases in its own convention. A
restriction (`role: restriction`) of the public API takes the one SQL name its
function deploys, the `sqlName` of its SQL signatures, else its `sqlfn`:
`tgeo_at_geom` is `TGeo.atGeometry` (`at_geometry` in Python), not the
`atGeom` its C name gives, `tpose_at_pose` is `TPose.atValue` and
`tfloat_value_at_timestamptz` is `TFloat.valueAtTimestamp`. A function serving
several SQL names keeps its own name, and so do a function of the internal
API (`temporal_value_at_timestamptz`, a variant over Datums), restrictions of
one class sharing one SQL name (`temporal_at_tstzset` and
`temporal_at_tstzspan` both deploy `atTime`), and one whose SQL name another
member of its class holds. 35 restrictions take their SQL name this way on the
catalog of MobilityDB 7a7d538319, under 11 renames.

### Methods named after their SQL function

A method is named after the rest of its C name, which can be the name of another
operation its class inherits: `tjsonb_insert` inserts a JSONB value into every
value of a temporal one, and `temporal_insert` inserts the instants of a temporal
value into another. SQL tells them apart, `tjsonbInsert` and `insert`, so a method
whose SQL function is its class name and an operation, where an ancestor holds that
operation under its bare SQL name, takes the whole SQL name: `TJsonb.tjsonbInsert`
beside the `insert` of every temporal class, as the operator `tjsonbContains`
stands beside `contains`. It is the one method the rule names on the catalog of
MobilityDB 560f181dc0.

### Records of several values

A function answering several values MEOS declares no struct for writes them
through out-parameters, and C names none of the values together. The model
states the record such a member answers, so every binding answers the same name
and the same fields: `objectModel.records.<Record>` holds its `doc` and its
`fields` in order, each with its C type, and the member carries `record`, which
names it and says for each field the out-parameter it is read from (`param`) or
that it is the function's own answer (`result`).

| Record | Fields | Members |
|---|---|---|
| `IndexNeighbor` | `id`, `distance` | `RTreeNNCursor.next`, `SPNNCursor.next` |
| `BoundingCircle` | `center`, `radius` | `Geometry.minimumBoundingRadius` |
| `PointCoords` | `xcoords`, `ycoords`, `zcoords`, `times` | `TPoint.coords` |

The `bool` a cursor's `next` answers says whether there is a record: at the end
of the walk the member answers the absent value of its language. The names are
curated in `meta/object-model.json` and the types are read from the signatures;
a record whose fields and out-parameters differ stops the run. A function whose
SQL signature states rows has no record: the columns name its answer in every
binding, and a record over it stops the run.

A field may be an array: the one the function answers (`shape.arrayReturn`) or
one it fills beside it (`shape.outputArrays`). Its type is the C type of the
array, `double *`, and its length the one count of the function, which is no
field. An array MEOS leaves NULL, the z coordinates of a point without Z, is an
empty array.

An array a function fills beside the one it answers takes its name from a column
of the rows of its SQL signatures, from a record, or flags the absent elements of
the answered array (`arrayShape.nulls`, the nodata pixels of `Raster.dumpValues`).
A member whose function fills an array nothing names stops the run.

### Untyped values

A public function taking or answering a `void *` states no type for it, so its
member is excluded (`ooExclude`, its `ooExcludeReason` naming the cause) and the
function stays in the low-level layer: `meos_array_add` and `meos_array_get`.
The array an index search fills is made by `MeosArray.createIndexResult`
(`index_result_create`) and its n-th id read by `MeosArray.id`
(`index_result_id`).

### Language sugar

A method carries `ooSugar`, a list, where a binding offers it through its
language's own syntax beside the named member:

| Value | Method | Offered as |
|---|---|---|
| `operator` | a predicate not excluded (`ooExclude`) | an operator overload |
| `cast` | a function whose name holds `_to_` | a conversion |
| `io` | a function whose name ends `_in` or `_out` | the parser and the string form |
| `size` | the count of a collection's members | the language's size protocol, where the language has one (Python's `len()` through `__len__`); the member keeps its own name |

A set is made of its base values and a span set of its spans, as
`typeRelations.byBase` relates each base type to its `set`, `span` and
`spanset`. A count is an accessor whose every SQL signature takes one set or
span set and answers an `integer`, and it is the size where, for every type it
is called on, the n-th accessor MEOS pairs it with (`num<X>s` with `<x>N`)
answers a member of that type: `set_num_values` with `valueN`
(`intset_value_n` answers an `integer`, `geoset_value_n` a `geometry` or a
`geography`) and `spanset_num_spans` with `spanN` (`spanset_span_n` answers the
span of each span set). The n-th accessor is a method of the count's class or of
a class below it, so the template's count is read through each instantiation's
accessor, and a class with no count of its own inherits its ancestor's.
`tstzspanset_num_timestamps` pairs with `timestampN`, which answers a
`timestamptz`, a bound of a span rather than a member, so it is no size; a span
is continuous, a box is no collection and a temporal value is a function of
time, so none of them has one. On the catalog of MobilityDB 6a6add23ff two
methods carry it, `Set.numValues` and `SpanSet.numSpans`.

### Members of a leaf's box

The algebra's `bbox` relations give the box of a family's values
(`TNumber` → `TBox`), and MEOS names a box function of one leaf's values
`<leaf prefix>box_<member>` (`tintbox_expand`, `tfloatbox_shift_scale`). Each
such prefix is a prefix of the box class, and the member is named with the
leaf's value type, its class name without the `T`: `tintbox_expand` is
`TBox.expandInt`, `tfloatbox_expand` `TBox.expandFloat`, `tbigintbox_value_tiles`
`TBox.valueTilesBigint`. The int, float and bigint forms all take a number, so
the suffix is what keeps them apart in a binding without overloading. A class
reached by the functions of several families that have the same members states
their suffixes in `memberSuffixes`: `tspatial_stats_make` is `NDStats.make` and
`geo_stats_make` `NDStats.makeGeo`.

### Constructors from base values

MEOS names a constructor from the values it is built of `<base>_to_<type>`
(`float_to_tbox`, `float_timestamptz_to_tbox`, `timestamptz_to_stbox`), so no
class prefix starts it. A pass after the operators assigns it to the class
`<type>` is the prefix of, when the function answers a value of that class,
under `<Type>.from<Base>` (`TBox.fromFloat`, `STBox.fromTimestamptz`), the
shape of the readers MEOS names `<type>_from_<format>` (`tbox_from_hexwkb` is
`TBox.fromHexWKB`). A template is instantiated from the SQL return type, so
`int_to_set` is `IntSet.fromInt`. A name the class's methods already hold
leaves the function unclassified, and so does one whose last token is no class
(`h3_cell_to_children`). `functionToClass` records the assignment with
`via: "fromBase"`.

### Operators

MEOS names an operator `<op>_<left>_<right>` (`ever_eq_tfloat_float`,
`left_stbox_stbox`, `union_span_span`) or `<op>_<operand>` (`tnot_tbool`),
so no class prefix starts it and the prefix rule leaves it out. Once each
class states its `cType`, a second pass assigns it by the **receiver-typed
rule**: the receiver is the type of the first parameter, read with the same
prefixes, and the member is the leading verb, the name cut at its first type
token, camelCased as every member is (`ever_eq_tfloat_float` → `TFloat.everEq`,
`nad_tfloat_tbox` → `TFloat.nad`, `left_stbox_stbox` → `STBox.left`). The first
parameter must really be a value of that class, so a conversion such as
`timestamptz_to_stbox`, whose first parameter is a timestamp, stays
unclassified.

Where the first operand is no class value (`sub_float_tfloat`, a float minus
a temporal float) the call is the operation reflected onto the right operand,
and its member is `r<op>` (`TFloat.rsub`). This is the spelling the MEOS.js
and PyMEOS hand layers give it (`radd`, `rsub`), so it never shares a name
with `sub_tfloat_float`, which computes the other difference.

The operators sit in `classes.<Class>.operators`, beside `methods`, because
one name there covers every overload the class has (`TFloat.nad` takes a
float, a `TFloat` or a `TBox`), and a binding whose language has no
overloading by argument type cannot emit a `methods` list that holds the
same name twice. Each entry is
`{function, role: "operator", scope: "operator", backing, ooName, receiver,
other}`: `receiver` is `left` or `right`, the operand the method is called
on, and `other` is the type token of the other operand. A binding groups the
entries by `ooName` and chooses the C function by the argument's type.
`functionToClass` records the assignment with `via: "operator"`.

Set, Span, SpanSet and Temporal are templates, and a C operator on one takes
the generic struct: `contains_set_int` and `contains_set_float` both take a
`Set *` and a number, so on Set no argument tells them apart. The template
is instantiated to the type the operator's SQL signatures name for its
receiver, the parameter the rule above chose, read in each signature's own
order where `sqlArgParams` gives one. Every MEOS type has the same spelling
in PostgreSQL, so that SQL type names the class once its type modifier is
dropped (`intset` is IntSet, `geometry(Point)` is Geometry). An operator moves
to the nearest class common to the types its signatures name, when that class
is below the one the rule chose, recording the template in `refinedFrom`
(`contains_set_int` is `IntSet.contains`, `contains_set_geo` over `geomset` and
`geogset` is `GeoSet.contains`). An operator over every instantiation stays on
the template (`contains_span_span` over every span type), so it covers today's
and tomorrow's. An operator SQL defines
for one instantiation only is a member of that one: `tcontains_tgeo_geo` is
declared for `tgeometry` alone, so it is `TGeometry.tcontains` and not a
method of `TGeomPoint`.

The other operand is instantiated the same way: `otherClass` is the nearest
class common to the types its signatures name there. `acontains_geo_tgeo`,
`acontains_geo_tcbuffer` and `acontains_geo_trgeometry` all take a
`Temporal *`, and their `otherClass` is TGeo, TCBuffer and TRGeometry. The
entry carries no `otherClass` where a signature names a type no class stands
for (a base value). An operator MEOS declares and SQL does not has no
signature to read, and its `otherClass` is the class its `other` token is the
prefix of, read as the receiver is read: the token must be a class prefix
exactly and the operand a value of that class. `mindistance_tcbuffer_tcbuffer`,
in `meos_cbuffer.h` alone, takes a TCBuffer.

Where the signatures name several pairs of classes, the nearest common
classes lose which goes with which: `contains_tnumber_numspan` is declared for
`(tint, intspan)`, `(tbigint, bigintspan)` and `(tfloat, floatspan)`, and its
entry is `TNumber.contains` with `otherClass` Span. The entry then carries
`instantiations`, one `{receiverClass, otherClass}` per pair the signatures
name, in sorted order. A binding with overloading emits a member per pair on
its receiver class, each calling the same C function
(`TFloat.contains(FloatSpan)`), and a binding without it tells the overloads
apart by both arguments. An entry whose signatures name one pair carries none:
`refinedFrom` and `otherClass` already state it.

A pair also carries an `ooName` where its signature calls the operation by
another name than the entry's. `left_span_span` is `spanLeft` over the number
spans and `spanBefore` over `datespan` and `tstzspan`, so its entry is
`Span.left` and its time pairs read
`{"receiverClass": "TsTzSpan", "otherClass": "TsTzSpan", "ooName": "before"}`:
the operation the signature's SQL name states after its class name, read as
the entry's own name is read from its `sqlfn`. A binding names the pair's
member by the pair's `ooName` where it has one, else by the entry's
(`TsTzSpan.before(TsTzSpan)` beside `IntSpan.left(IntSpan)`). Only a forward
entry named by that rule names its pairs, and a pair its signatures call by
two operations (`eIntersects` and `aIntersects`, told apart by a bound
argument) has no name of its own. An entry whose one pair is named states it.

Base-type
arithmetic and comparisons (`add_int32_int32`, `eq_date_timestamp`) have no
class to belong to and stay unclassified.

### Functions no name places

A public function with a SQL name that the rules above leave out is placed by its
SQL signatures, so that each function a user calls in SQL is reached in every binding.

The **first SQL argument** names the class: `h3GridRing(h3index, integer)` is
`H3Index.h3GridRing` and `tjsonArrayLength(ttext)` is `TText.tjsonArrayLength`. The
argument must also be the first C parameter and a value of the class there. A function
whose signatures name several classes is a member of each: `tpcboxes` is a member of
`TPCPoint` and of `TPCPatch`, since their common class `TSpatial` would offer it on a
`TGeomPoint` too. Where the signatures name every class below one, it is a member of that
one: `lineLocatePoint` over `geometry` and `geography` is `Geo.lineLocatePoint`. An
operator of two operands is an entry of `operators`, with the `otherClass` of the
signatures of its receiver (`contains_numspan_tnumber` is `IntSpan.contains(TInt)` and
`FloatSpan.contains(TFloat)`); any other is an entry of `methods` of
`scope: "firstArgument"` under its SQL name. `functionToClass` records
`via: "firstArgument"`, and `classes` where there are several.

Where the first argument is no value of a class, or there is none, the function is one
**of the module**: `objectModel.functions` lists it as
`{function, role: "function", scope: "module", backing, ooName}`, and `functionToClass`
records `via: "module"`. `ooName` is its SQL name (`meosVersion`, `srsSRID`, `round`).
SQL tells the functions of one name apart by their types; for a binding without
overloading, one over an array adds the class of its elements and `Array`
(`roundPoseArray`), and one whose C name ends its verb with what tells it apart adds that
ending (`makePoint2d`).

An internal function and a step of an aggregate (`int_extent_transfn`) are in neither.

## The error contract

MEOS has a single raise mechanism:
`meos_error(int errlevel, int errcode, const char *fmt, ...)`, where
`errcode` is an `errorCode` enum value. `objectModel.errors.codes` carries
the full taxonomy (verbatim, drift-gated against `meos.h`).
`objectModel.errors.raises` is derived by a static scan of the MobilityDB
C sources: the literal `meos_error` codes in each function body, plus one
indirection level through the `ensure_*` argument guards (tagged
`via: "direct" | "ensure"`). If the sources are unavailable the scan is a
no-op and `errors.status = "source-unavailable"` — an honest signal,
never a fabricated empty set.

`objectModel.errors` also states the error every binding raises for a
code: `base` names the base, `MeosException`, and every code but
`MEOS_SUCCESS` carries `exception`, `Meos` + the code's words +
`Exception`, the code read without `MEOS_ERR_` or `MEOS_`, each word
capitalized and the acronyms spelled as the member names spell them
(`MEOS_ERR_TEXT_INPUT`: `MeosTextInputException`, `MEOS_ERR_MFJSON_INPUT`:
`MeosMFJSONInputException`, `MEOS_ERR_GEOJSON_OUTPUT`:
`MeosGeoJSONOutputException`). A binding declares the base and one error
directly under it per code, under these names, and derives none.

## Irregularities (corrections worklist)

Making the implicit model explicit surfaces irregularities in *both*
MEOS and PyMEOS (a decade of manual evolution). They are carried verbatim
in `objectModel.corrections` as a durable, reviewable worklist
(`OM-M*` = MEOS-side, `OM-P*` = PyMEOS-side), e.g.:

- **OM-M1** the class `TGeo` is broad (manual = `tgeo_type_all`) but the
  narrow C `tgeo_type()` and most `tgeo_*` functions reject points —
  API applicability is narrower than class membership.
- **OM-M2** `tgeometry_type()` means *geometry-based (non-geodetic)*, not
  *is the TGeometry type* — a misnomer paired with `tgeodetic_type()`.
- **OM-M3** `TRGeometry`'s base type is `T_POSE` (base ≠ name).
- **OM-M4** `talpha_type` is a real grouping with no user-facing class.
- **OM-M6** the manual Figure 7.1 is partial (spatial-only) and draws no
  `TPoint`; the model is the superset and adds `TPoint` under `TGeo`.
- **OM-M7** `tpcpoint`/`tpcpatch` are planned but absent from master
  MEOS and the figure — out of the drift-gated SoT until MEOS adds them.

Reporting only — the fixes land as separate PRs in those repos by their
own sessions.

## Drift gate

The curated lattice cannot silently drift from MEOS:
`tests/test_object_model.py::DriftGate` re-derives every membership set
from the MobilityDB sources (the predicate bodies, `MEOS_TEMPTYPE_CATALOG`,
the `tempSubtype` and `errorCode` enums) and asserts the curated meta
matches. (Public model excludes the internal `T_TDOUBLE{2,3,4}`
aggregation types.) Run `python setup.py` to fetch the sources, then
`python3 tests/test_object_model.py`.

## Provenance

Discussion MobilityDB#861 (edge-to-cloud portability). Source of truth:
MobilityDB `meos/src/temporal/meos_catalog.c` (predicates +
`MEOS_TEMPTYPE_CATALOG`) and `meos/include/meos.h` (`tempSubtype`,
`errorCode`).
