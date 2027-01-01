"""State how a value SQL holds as ``bytea`` becomes the MEOS value a function takes.

The statistics of MEOS (``SpanStats``, ``TemporalStats``, ``NDStats``) have no SQL type: an
SQL function takes and returns them as the ``bytea`` a pair of MEOS functions writes and
reads, ``span_stats_serialize`` and ``span_stats_deserialize``. Each parameter and each
result of such a function states its own function of the pair:

- a parameter ``"bytes": {"decoder": "span_stats_deserialize", "free": "span_stats_free"}``
- a result ``"bytes": {"encoder": "span_stats_serialize", "free": "span_stats_free"}``

``free`` releases the value the reader made, or the one the function returned and the writer
wrote: the statistics hold allocations of their own, so releasing the pointer alone leaks them.

The fact is one of the parameter and not of its class, as #state_type_encodings of
parser/codecs.py states for the WKB of a type: ``NDStats`` holds the statistics of
temporal values and those of geometries, each read by a function that refuses the other, so
the pair is the one the name of the function begins with (``geo_stats_sel`` reads with
``geo_stats_deserialize``). A class with a single pair has no such choice
(``temporal_stats_joinsel`` and ``tspatial_stats_joinsel`` read a ``TemporalStats`` alike).
"""

from parser.enrich import _base

_READ, _WRITE, _FREE = "_deserialize", "_serialize", "_free"


def _classes(f):
    """The class of each parameter of ``f`` and that of its result."""
    return [_base(p.get("cType") or "") for p in f.get("params") or []], _base(f["returnType"].get("c") or "")


def _pairs(fns):
    """{class: {stem: (reader, writer, release)}} of the functions named as a pair whose reader
    answers the class its writer takes; the release is the function of the same name taking that
    class alone and returning nothing, or None."""
    names = {f["name"]: f for f in fns}
    out = {}
    for name, f in names.items():
        if not name.endswith(_READ):
            continue
        stem = name[: -len(_READ)]
        writer = names.get(stem + _WRITE)
        cls = _classes(f)[1]
        if writer and _classes(writer)[0][:1] == [cls]:
            free = names.get(stem + _FREE)
            released = free is not None and _classes(free) == ([cls], "void")
            out.setdefault(cls, {})[stem] = (name, writer["name"], free["name"] if released else None)
    return out


def _pair(pairs, name):
    """The pair of ``pairs`` the function ``name`` uses, or None when the name decides
    between none of several."""
    if len(pairs) == 1:
        return next(iter(pairs.values()))
    stems = [s for s in pairs if name.startswith(s + "_")]
    return pairs[max(stems, key=len)] if stems else None


def attach_serialized(idl):
    """(idl, number of functions, errors): ``bytes`` stated on the parameters and results
    this module's docstring describes, and the functions whose signatures do not say which
    of their values is a ``bytea``."""
    fns = [f for f in idl.get("functions", []) if f.get("api") == "public"]
    pairs = _pairs(fns)
    errors, count = [], 0
    for f in fns:
        sigs = f.get("sqlSignatures") or []
        classes, ret = _classes(f)
        taken = [i for i, c in enumerate(classes) if c in pairs]
        nbytes = {(s.get("args") or []).count("bytea") for s in sigs}
        reads = bool(taken) and nbytes not in (set(), {0})
        writes = ret in pairs and {s.get("ret") for s in sigs} == {"bytea"}
        if reads and nbytes != {len(taken)}:
            errors.append(f"{f['name']}: {len(taken)} serialized parameter(s), {sorted(nbytes)} bytea argument(s)")
            continue
        for slot, cls, key, side in [(f["params"][i], classes[i], "decoder", 0) for i in taken if reads] + (
            [(f["returnType"], ret, "encoder", 1)] if writes else []
        ):
            pair = _pair(pairs[cls], f["name"])
            if pair is None:
                errors.append(f"{f['name']}: no pair of {cls} has the name of the function")
                continue
            if pair[2] is None:
                errors.append(f"{f['name']}: no function releases the {cls} {pair[0]} makes")
                continue
            slot["bytes"] = {key: pair[side], "free": pair[2]}
        count += reads or writes
    return idl, count, errors
