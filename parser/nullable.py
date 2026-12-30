"""Extract per-parameter nullability from the MEOS C Doxygen as the SoT.

A MEOS function parameter accepts NULL iff its Doxygen ``@param`` entry carries
the ``@nullable`` tag, e.g. ``@param[in] newjb New value @nullable``.  The tag sits
inside the entry of the parameter it qualifies, so renaming the parameter edits the
line that carries both; on an output it states that a caller may pass NULL to skip
it.  A description saying ``NULL`` in prose states nothing here: it describes a
value written or another argument.  This is the single source of truth the codegens consume — grounded in
the C code, keyed by parameter name, and cross-checked in MobilityDB against the PG
layer (a SQL function declared without ``STRICT`` + the wrapper's ``PG_ARGISNULL``
guards).

The extractor walks the MEOS sources, pairs each Doxygen block with the function
it documents, and records the params whose description carries the tag.  The
result feeds ``shape.nullable`` in the IDL so every binding can guard the param.

The ``@nullable_elements`` tag of the same entry states that an element of the array may
be NULL, the path of a JSON value for one, and feeds ``params[].nullableElements``: a
binding refuses a NULL element of every other array.
"""

from __future__ import annotations

import re
from pathlib import Path

# The Doxygen block of a function and the files that carry it are the ones every
# @param reader shares (#extract_outparams), so a block separated from its function
# by an `#if MEOS` guard in pgtypes/ is paired with it here too.
from parser.outparam import _FUNC, doxygen_sources

# One @param entry: capture the direction, the (possibly comma-separated) names and
# the description, which runs to the next line opening a Doxygen command.
_PARAM = re.compile(
    r"@param\[(?P<dir>[^\]]*)\]\s+(?P<names>\w+(?:\s*,\s*\w+)*)\s+(?P<desc>.*?)"
    r"(?=\n\s*\*\s*@|\*/|\Z)",
    re.S,
)
# The @nullable tag inside a @param description, of an input or of an output a
# caller may pass as NULL to skip it. A line opening with @nullable ends the
# description before it, so the tag is read only where it qualifies one entry.
_TAG = re.compile(r"(?<![\w@])@nullable\b")
# The @nullable_elements tag, of an array whose elements may be NULL; #_TAG, which names
# the array itself, does not match it.
_ELEMENTS_TAG = re.compile(r"(?<![\w@])@nullable_elements\b")
# The @freed and @borrowed tags of a @param entry, read by #attach_ownership of
# parser/ownership.py and removed, as @nullable is, from the description a binding shows.
_FREED_TAG = re.compile(r"(?<![\w@])@(?:freed\b(?:\{\w+\})?|borrowed\b)")


def _comment_text(text: str) -> str:
    """The words of a piece of a Doxygen block on one line, the leading ``*`` of each
    line removed and the whitespace collapsed."""
    return " ".join(" ".join(ln.strip().lstrip("*") for ln in text.splitlines()).split())


def _tagged_params(meos_root: str | Path, tag: re.Pattern[str]) -> dict[str, list[str]]:
    """Return ``{function: [params]}``, the parameters whose ``@param`` entry carries
    the tag, from the MEOS C sources (#doxygen_sources)."""
    out: dict[str, list[str]] = {}
    for f in doxygen_sources(meos_root):
        txt = Path(f).read_text(errors="ignore")
        for m in _FUNC.finditer(txt):
            name = m.group("name")
            for pm in _PARAM.finditer(m.group("doc")):
                if not tag.search(pm.group("desc")):
                    continue
                for p in (n.strip() for n in pm.group("names").split(",")):
                    out.setdefault(name, [])
                    if p and p not in out[name]:
                        out[name].append(p)
    return out


def extract_nullable(meos_root: str | Path) -> dict[str, list[str]]:
    """Return ``{function: [nullable params]}`` (#_tagged_params)."""
    return _tagged_params(meos_root, _TAG)


def extract_nullable_elements(meos_root: str | Path) -> dict[str, list[str]]:
    """Return ``{function: [arrays whose elements may be NULL]}``, as #extract_nullable
    returns the parameters that may be NULL themselves."""
    return _tagged_params(meos_root, _ELEMENTS_TAG)


def extract_param_docs(meos_root: str | Path) -> dict[str, dict[str, str]]:
    """Return ``{function: {parameter: description}}`` from the MEOS C Doxygen, the
    ``@param`` text #extract_nullable reads, on one line (#_comment_text) and the
    @nullable, @nullable_elements, @freed and @borrowed tags removed, over the same
    files."""
    out: dict[str, dict[str, str]] = {}
    for f in doxygen_sources(meos_root):
        txt = Path(f).read_text(errors="ignore")
        for m in _FUNC.finditer(txt):
            docs = out.setdefault(m.group("name"), {})
            for pm in _PARAM.finditer(m.group("doc")):
                desc = pm.group("desc")
                for tag in (_TAG, _ELEMENTS_TAG, _FREED_TAG):
                    desc = tag.sub("", desc)
                desc = _comment_text(desc)
                for p in (n.strip() for n in pm.group("names").split(",")):
                    if p:
                        docs.setdefault(p, desc)
    return out


def merge_nullable(idl: dict, meos_root: str | Path) -> tuple[dict, int]:
    """Fold the extracted nullability into each function's ``shape.nullable``."""
    nul = extract_nullable(meos_root)
    n = 0
    for func in idl["functions"]:
        params = nul.get(func["name"])
        if not params:
            continue
        present = {p["name"] for p in func.get("params", [])}
        keep = [p for p in params if p in present]
        if keep:
            func.setdefault("shape", {})["nullable"] = keep
            n += len(keep)
    return idl, n


def merge_nullable_elements(idl: dict, meos_root: str | Path) -> tuple[dict, int]:
    """State ``nullableElements`` on each parameter whose elements may be NULL, as
    #merge_nullable folds the parameters that may be NULL themselves."""
    elements = extract_nullable_elements(meos_root)
    n = 0
    for func in idl["functions"]:
        for p in func.get("params", []):
            if p["name"] in elements.get(func["name"], ()):
                p["nullableElements"] = True
                n += 1
    return idl, n


# The @brief of a Doxygen block: its text runs to the next line opening a command, to a
# blank comment line, or to the end of the block, as #_PARAM reads a @param entry.
_BRIEF = re.compile(r"@brief\s+(?P<text>.*?)(?=\n\s*\*\s*@|\n\s*\*\s*\n|\*/|\Z)", re.S)


def extract_briefs(meos_root: str | Path) -> dict[str, str]:
    """Return ``{function: brief}`` from the MEOS C Doxygen, the ``@brief`` of the block
    #extract_param_docs reads, on one line (#_comment_text), over the same files; a
    function documented twice keeps its first brief."""
    out: dict[str, str] = {}
    for f in doxygen_sources(meos_root):
        txt = Path(f).read_text(errors="ignore")
        for m in _FUNC.finditer(txt):
            bm = _BRIEF.search(m.group("doc"))
            if not bm:
                continue
            text = _comment_text(bm.group("text"))
            if text:
                out.setdefault(m.group("name"), text)
    return out


def attach_function_docs(idl: dict, meos_root: str | Path) -> tuple[dict, int]:
    """Give each catalog function the ``doc`` its Doxygen ``@brief`` states
    (#extract_briefs), as #merge_nullable folds its ``@nullable`` tags; a function the
    meta already documents keeps that ``doc``."""
    briefs = extract_briefs(meos_root)
    n = 0
    for func in idl["functions"]:
        brief = briefs.get(func["name"])
        if brief and not func.get("doc"):
            func["doc"] = brief
            n += 1
    return idl, n
