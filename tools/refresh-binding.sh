#!/usr/bin/env bash
# refresh-binding.sh — refresh ONE MobilityDB binding against the latest MEOS API, end to end,
# with one command. The single generic entry point for every binding (Go, Rust, Python, C#,
# and the JVM consumers): it composes the pieces that already define each leg and adds no
# derivation logic of its own, only the sequencing and the sibling checkouts, so it cannot
# drift from CI:
#   1. tools/provision-meos.sh          derives the catalog (and, for native/FFI bindings,
#                                        builds libmeos) from a MobilityDB checkout;
#   2. [JVM only] JMEOS regen-from-catalog.sh   builds the jar the JVM consumers bind;
#   3. the binding's own generate + build   regenerates its surface from the catalog.
#
# By default MobilityDB is taken at its latest master, so the refresh tracks the newest MEOS
# API. Point --mdb (or $MDB) at an existing checkout to refresh against in-flight work on any
# branch; a binding that pins a MEOS ref sets MDB_REF in its tools/refresh.conf.
#
# The binding describes its last leg in tools/refresh.conf (sourced). All keys are optional
# except BUILD_CMD:
#     ENGINE=go                             # informational label
#     BUILD_DIR=.                           # dir BUILD_CMD runs from, relative to the repo ("." = root)
#     BUILD_LIBMEOS=true                    # true for native/FFI bindings; false for pure-catalog
#     MDB_REF=master                        # MobilityDB ref to derive from (pinned bindings override)
#     FAMILIES=-DALL=ON                     # cmake family flags for the libmeos build
#     CATALOG_DEST=tools/meos-idl.json      # where to stage the catalog, relative to the repo
#     GENERATOR_DEST=tools                  # where to stage the JVM generator and its ledgers (JVM consumers)
#     JMEOS_COORDS=org.jmeos:meos:1.0       # JVM only: build+install the JMEOS jar as these coords
#     DEPENDS=PyMEOS-CFFI                   # a sibling binding whose own refresh.conf leg runs first,
#                                           # against the same libmeos and catalog, here and in
#                                           # the refresh-binding action
#     WARN_PATHS='^src/'                    # regex of the first-party sources a warning is counted in;
#                                           # read by the local receipt, not by this script
#     BUILD_CMD='<generate + build + test>' # run from <repo>/<BUILD_DIR>
# Four keys more are read by the refresh-binding action (.github/actions/refresh-binding),
# which regenerates a binding from master on its schedule and opens a pull request on drift:
#     GEN_CMD='<generate>'                  # the regeneration alone, run from <repo>/<BUILD_DIR>
#                                           # with $PREFIX and $CATALOG, the catalog at CATALOG_DEST,
#                                           # and $MDB_SRC_ROOT, the checkout it is derived from
#     GEN_PATHS='src/generated tools/x'     # every path GEN_CMD and ADVANCE_PIN write
#     ADVANCE_PIN='<rewrite the pin>'       # a binding that pins a MobilityDB commit only: rewrite
#                                           # the pin to $SOURCE_COMMIT, the catalog's sourceCommit
#     CHECKS='ci.yml'                       # the workflows that check a pull request, each taking
#                                           # workflow_dispatch: the action dispatches them on the
#                                           # refresh branch when it pushes with GITHUB_TOKEN
# BUILD_CMD runs with $PREFIX (libmeos install prefix, empty when BUILD_LIBMEOS=false),
# $CATALOG (absolute catalog path), $MDB_SRC_ROOT (the MobilityDB checkout the catalog is derived
# from, whose manual a generator of tests reads), $JAR (JVM only) and $MEOSAPI (this repository, whose
# tools/check-test-outcome.py a binding's CI runs as an action) exported.  The binding's own suite always
# runs: a refresh that skipped it reported a compile as a refresh, and the tests are the only
# thing that tells a regenerated surface from a merely well-formed one.
#
# Usage:
#   tools/refresh-binding.sh --binding <path> [options]
#
# Options:
#   --binding <path>    The binding repo to refresh (has tools/refresh.conf). Default: $PWD.
#                       (--consumer is accepted as an alias.)
#   --work-dir <path>   Scratch for sibling clones and the libmeos prefix. Default: <binding>/.meos-chain.
#   --mdb <path>        Existing MobilityDB checkout (any branch), used as-is. Env: MDB. Given with
#                       --mdb-ref, the checkout must be at that ref: the refresh refuses it otherwise.
#   --jmeos <path>      Existing JMEOS checkout (JVM bindings), used as-is. Env: JMEOS.
#   --meos-api <path>   MEOS-API repo (holds provision-meos.sh). Default: this script's repo.
#   --mdb-ref <ref>     Override the MobilityDB ref (else refresh.conf MDB_REF, else master).
#   --jmeos-ref <ref>   JMEOS ref when --jmeos is not given. Default: main.
#   --depends <path>    Existing checkout of the DEPENDS binding, used as-is. Env: DEPENDS_DIR.
#                       Otherwise the binding's branch name is cloned when the sibling has it,
#                       else its default branch, as a binding's CI picks the sibling it builds.
#   --families <flags>  Override the cmake family flags (else refresh.conf FAMILIES, else -DALL=ON).
#   --force             Rebuild libmeos even when the MobilityDB commit is unchanged.
#   -h, --help
set -euo pipefail
# A command substitution runs with errexit too, so a step that fails inside one stops the
# refresh: resolve_repo's fetch of a ref the remote does not have would otherwise leave the
# earlier checkout in place and the refresh would derive from it.
shopt -s inherit_errexit

usage() { sed -n '2,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p;}' "$0"; }

BINDING="$PWD"
WORK_DIR=""
MDB="${MDB:-}"
JMEOS="${JMEOS:-}"
MEOSAPI="${MEOSAPI:-$(cd "$(dirname "$0")/.." && pwd)}"
MDB_REF_CLI=""
JMEOS_REF="main"
DEPENDS_DIR="${DEPENDS_DIR:-}"
FAMILIES_CLI=""
FORCE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --binding|--consumer) BINDING="$2"; shift 2 ;;
    --work-dir)  WORK_DIR="$2"; shift 2 ;;
    --mdb)       MDB="$2"; shift 2 ;;
    --jmeos)     JMEOS="$2"; shift 2 ;;
    --meos-api)  MEOSAPI="$(cd "$2" && pwd)"; shift 2 ;;
    --mdb-ref)   MDB_REF_CLI="$2"; shift 2 ;;
    --jmeos-ref) JMEOS_REF="$2"; shift 2 ;;
    --depends)   DEPENDS_DIR="$2"; shift 2 ;;
    --families)  FAMILIES_CLI="$2"; shift 2 ;;
    --force)     FORCE=1; shift ;;
    -h|--help)   usage; exit 0 ;;
    *) echo "refresh-binding.sh: unknown argument '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

step() { echo; echo "==> $*" >&2; }

BINDING="$(cd "$BINDING" && pwd)"
[ -f "$BINDING/tools/refresh.conf" ] || {
  echo "refresh-binding.sh: '$BINDING' has no tools/refresh.conf" >&2; exit 2; }
[ -f "$MEOSAPI/tools/provision-meos.sh" ] || {
  echo "refresh-binding.sh: no tools/provision-meos.sh under --meos-api '$MEOSAPI'" >&2; exit 2; }
: "${WORK_DIR:=$BINDING/.meos-chain}"
mkdir -p "$WORK_DIR"
WORK_DIR="$(cd "$WORK_DIR" && pwd)"

# Read the binding's last-leg description; apply defaults, then let CLI flags override.
ENGINE=""; BUILD_DIR="."; BUILD_LIBMEOS="true"; MDB_REF="master"
FAMILIES="-DALL=ON"; CATALOG_DEST="tools/meos-idl.json"; JMEOS_COORDS=""; BUILD_CMD=""
GENERATOR_DEST=""; DEPENDS=""
# shellcheck source=/dev/null
. "$BINDING/tools/refresh.conf"
[ -n "$BUILD_CMD" ] || { echo "refresh.conf: BUILD_CMD is required" >&2; exit 2; }
[ -n "$MDB_REF_CLI" ]  && MDB_REF="$MDB_REF_CLI"
[ -n "$FAMILIES_CLI" ] && FAMILIES="$FAMILIES_CLI"

# A sibling is either an existing checkout (used as-is, any branch) or a fresh clone of the
# given ref into the work dir, kept current on re-runs.
resolve_repo() {  # name url ref existing_path -> echoes absolute path
  local name="$1" url="$2" ref="$3" existing="$4" dir
  if [ -n "$existing" ]; then
    (cd "$existing" && pwd); return
  fi
  dir="$WORK_DIR/$name"
  if [ -d "$dir/.git" ]; then
    # The clone is the refresh's own, and the files an earlier refresh generated into it (a
    # DEPENDS binding's pymeos_cffi/functions.py) are its output: the ref is checked out over
    # them and what they added is removed, so the clone holds the ref as the fresh clone of
    # #resolve_repo below does
    git -C "$dir" fetch --quiet "$url" "$ref"
    git -C "$dir" checkout --quiet --force FETCH_HEAD
    git -C "$dir" clean --quiet -fdx
  else
    # --branch takes a branch or a tag, so a pinned binding's commit SHA falls through to a
    # full clone -- which lands on the default branch and must still be moved onto the ref.
    git clone --quiet --depth 1 --branch "$ref" "$url" "$dir" 2>/dev/null \
      || { git clone --quiet "$url" "$dir" && git -C "$dir" checkout --quiet "$ref"; }
  fi
  (cd "$dir" && pwd)
}

step "Resolving MobilityDB @ ${MDB:-$MDB_REF} (MEOS-API $MEOSAPI)"
MDB_GIVEN="$MDB"
MDB="$(resolve_repo MobilityDB https://github.com/MobilityDB/MobilityDB "$MDB_REF" "$MDB")"
MDB_COMMIT="$(git -C "$MDB" rev-parse HEAD 2>/dev/null || echo unknown)"
# An existing checkout is used as-is, so an --mdb-ref given with it names the commit that
# checkout must hold: the refresh never moves a checkout it did not make, and a catalog derived
# from another commit would move a pinned binding's pin to that commit.
if [ -n "$MDB_GIVEN" ] && [ -n "$MDB_REF_CLI" ]; then
  MDB_WANT="$(git -C "$MDB" rev-parse --verify --quiet "$MDB_REF_CLI^{commit}")" \
    || { echo "refresh-binding.sh: --mdb-ref $MDB_REF_CLI names no commit of the --mdb checkout $MDB" >&2; exit 2; }
  [ "$MDB_WANT" = "$MDB_COMMIT" ] \
    || { echo "refresh-binding.sh: --mdb-ref $MDB_REF_CLI is $MDB_WANT, but the --mdb checkout $MDB is at $MDB_COMMIT: check $MDB_REF_CLI out there, or drop --mdb-ref to refresh against the checkout as it is" >&2; exit 2; }
fi
echo "MobilityDB $MDB ($MDB_COMMIT)" >&2

PREFIX="$WORK_DIR/prefix"
CATALOG="$WORK_DIR/meos-idl.json"
LIBMEOS="$PREFIX/lib/libmeos.so"
STAMP="$WORK_DIR/.mdb-commit"

# What the parse needs is that the requirements are INSTALLED, not that pip ran: a plain
# `pip install` aborts with `error: externally-managed-environment` on the Debian/Ubuntu system
# interpreter (PEP 668), which failed the refresh on a machine that already had every requirement.
# So check the distributions first and install only what is missing, into the user site PEP 668
# does allow when the interpreter refuses a system-wide write.
missing_python_reqs() {
  python3 - "$MEOSAPI/requirements.txt" <<'PYREQ'
import re, sys
from importlib.metadata import PackageNotFoundError, version

missing = []
for line in open(sys.argv[1], encoding="utf-8"):
    spec = line.split("#")[0].strip()
    if not spec:
        continue
    name = re.split(r"[<>=!~;\[]", spec, maxsplit=1)[0].strip()
    try:
        version(name)
    except PackageNotFoundError:
        missing.append(name)
print(" ".join(missing))
PYREQ
}

step "Python dependencies for the catalog parse"
reqs_missing="$(missing_python_reqs)"
if [ -z "$reqs_missing" ]; then
  echo "every requirement in $MEOSAPI/requirements.txt is already installed" >&2
else
  echo "installing missing Python requirement(s): $reqs_missing" >&2
  python3 -m pip install --quiet -r "$MEOSAPI/requirements.txt" \
    || python3 -m pip install --quiet --user -r "$MEOSAPI/requirements.txt"
  reqs_missing="$(missing_python_reqs)"
  [ -z "$reqs_missing" ] || {
    echo "refresh-binding.sh: Python requirement(s) still missing after install: $reqs_missing" >&2
    exit 1
  }
fi

# The catalog (and, for native/FFI bindings, libmeos) — the slow leg. Skip it when the commit,
# the family flags and the build-libmeos choice are all already current, unless --force.
# The parser that derives the catalog is part of what the cached catalog is derived FROM, so the
# MEOS-API revision is in the key: without it, a fix to the parse produced the same key as the run
# that predated it, the stale catalog was reported "already current", and the refresh silently
# regenerated the binding from the output the fix was meant to replace. A working tree with
# uncommitted changes carries no revision that distinguishes it, so it never matches a cached key.
MEOSAPI_REV="$(git -C "$MEOSAPI" rev-parse HEAD 2>/dev/null || echo unknown)"
if [ -n "$(git -C "$MEOSAPI" status --porcelain 2>/dev/null)" ]; then
  MEOSAPI_REV="$MEOSAPI_REV-dirty-$(date +%s)"
fi
# The MobilityDB checkout is the other source, and an --mdb checkout is used as is: with uncommitted
# changes its HEAD names none of them, so it never matches a cached key either.
MDB_REV="$MDB_COMMIT"
if [ -n "$(git -C "$MDB" status --porcelain 2>/dev/null)" ]; then
  MDB_REV="$MDB_REV-dirty-$(date +%s)"
fi
STAMP_KEY="$MDB_REV $FAMILIES libmeos=$BUILD_LIBMEOS meos-api=$MEOSAPI_REV"
provision_current=0
if [ "$FORCE" = 0 ] && [ -f "$CATALOG" ] && [ "$(cat "$STAMP" 2>/dev/null)" = "$STAMP_KEY" ]; then
  if [ "$BUILD_LIBMEOS" != "true" ] || [ -f "$LIBMEOS" ]; then provision_current=1; fi
fi
if [ "$provision_current" = 1 ]; then
  step "catalog + libmeos already current for $MDB_COMMIT ($FAMILIES) (use --force to rebuild)"
else
  step "Deriving the catalog from MobilityDB $MDB_COMMIT ($FAMILIES, build-libmeos=$BUILD_LIBMEOS)"
  if [ "$BUILD_LIBMEOS" = "true" ]; then
    "$MEOSAPI/tools/provision-meos.sh" --mdb-src "$MDB" --build-libmeos \
      --families "$FAMILIES" --parse-prefix "$PREFIX" --catalog-out "$CATALOG"
  else
    "$MEOSAPI/tools/provision-meos.sh" --mdb-src "$MDB" --catalog-out "$CATALOG"
  fi
  echo "$STAMP_KEY" > "$STAMP"
fi
[ "$BUILD_LIBMEOS" = "true" ] || { PREFIX=""; LIBMEOS=""; }

# JVM only: build + install the JMEOS jar the consumers bind.
JAR=""
if [ -n "$JMEOS_COORDS" ]; then
  JMEOS="$(resolve_repo JMEOS https://github.com/MobilityDB/JMEOS "$JMEOS_REF" "$JMEOS")"
  step "Building and installing the JMEOS jar ($JMEOS_COORDS) from the catalog"
  CATALOG="$CATALOG" LIBMEOS="$LIBMEOS" "$JMEOS/tools/regen-from-catalog.sh"
  IFS=: read -r G A V <<EOF
$JMEOS_COORDS
EOF
  mvn -q -f "$JMEOS/pom.xml" install:install-file \
    -Dfile="$JMEOS/jar/JMEOS.jar" -DgroupId="$G" -DartifactId="$A" -Dversion="$V" -Dpackaging=jar
  JAR="$JMEOS/jar/JMEOS.jar"
fi

# Stage the catalog where the generator reads it, when CATALOG_DEST is set. A binding whose
# generator takes the catalog path as an argument sets CATALOG_DEST= (empty) and reads $CATALOG.
if [ -n "$CATALOG_DEST" ]; then
  mkdir -p "$(dirname "$BINDING/$CATALOG_DEST")"
  cp "$CATALOG" "$BINDING/$CATALOG_DEST"
fi

# Stage the JVM generator beside the catalog, when GENERATOR_DEST is set. JMEOS owns it: the
# generator emits calls into the `functions.GeneratedFunctions` JMEOS produces, so the two move
# together. Each consumer receives the same copy rather than vendoring its own, staged rather
# than committed exactly as the catalog is, so a consumer's tree holds no copy to go stale.
# The ledgers the generator checks a surface against (`--gaps`, JMEOS's tools/*-gaps.txt) are
# staged with it: they describe what that generator leaves out, so they move with it too.
if [ -n "$GENERATOR_DEST" ]; then
  [ -n "$JMEOS" ] || { echo "GENERATOR_DEST needs the JMEOS checkout (set JMEOS_COORDS)" >&2; exit 2; }
  mkdir -p "$BINDING/$GENERATOR_DEST"
  cp "$JMEOS/tools/codegen_jvm.py" "$JMEOS"/tools/*-gaps.txt "$BINDING/$GENERATOR_DEST/"
fi

MDB_SRC_ROOT="$MDB"
export PREFIX CATALOG JAR MEOSAPI MDB_SRC_ROOT
# A binding built over another (PyMEOS over PyMEOS-CFFI) runs that sibling's own leg first, from
# the sibling's refresh.conf, against the same libmeos and catalog, as JMEOS's leg runs before a
# JVM consumer's: the sibling states its build once, and every binding over it reuses the
# statement. The sibling's keys are read in a subshell, so they never reach this binding's.
if [ -n "$DEPENDS" ]; then
  if [ -z "$DEPENDS_DIR" ]; then
    BRANCH="$(git -C "$BINDING" rev-parse --abbrev-ref HEAD 2>/dev/null || echo HEAD)"
    URL="https://github.com/MobilityDB/$DEPENDS"
    if [ "$BRANCH" != HEAD ] && git ls-remote --exit-code --heads "$URL" "$BRANCH" >/dev/null 2>&1; then
      DEP_REF="$BRANCH"
    else
      DEP_REF="$(git ls-remote --symref "$URL" HEAD | sed -n 's|^ref: refs/heads/\([^[:space:]]*\).*|\1|p')"
    fi
    DEPENDS_DIR="$(resolve_repo "$DEPENDS" "$URL" "$DEP_REF" "")"
  fi
  DEPENDS_DIR="$(cd "$DEPENDS_DIR" && pwd)"
  [ -f "$DEPENDS_DIR/tools/refresh.conf" ] \
    || { echo "DEPENDS=$DEPENDS: $DEPENDS_DIR has no tools/refresh.conf" >&2; exit 2; }
  step "Building $DEPENDS from its own refresh.conf ($DEPENDS_DIR)"
  (
    BUILD_DIR="."; CATALOG_DEST="tools/meos-idl.json"; BUILD_CMD=""
    # shellcheck source=/dev/null
    . "$DEPENDS_DIR/tools/refresh.conf"
    [ -n "$BUILD_CMD" ] || { echo "$DEPENDS refresh.conf: BUILD_CMD is required" >&2; exit 2; }
    if [ -n "$CATALOG_DEST" ]; then
      mkdir -p "$(dirname "$DEPENDS_DIR/$CATALOG_DEST")"
      cp "$CATALOG" "$DEPENDS_DIR/$CATALOG_DEST"
    fi
    cd "$DEPENDS_DIR/$BUILD_DIR" && eval "$BUILD_CMD"
  )
fi
step "Building the ${ENGINE:-binding} surface from the catalog"
( cd "$BINDING/$BUILD_DIR" && eval "$BUILD_CMD" )

step "Done — ${ENGINE:-binding} refreshed against MobilityDB $MDB_COMMIT"
if [ -n "$CATALOG_DEST" ]; then echo "  catalog : $BINDING/$CATALOG_DEST" >&2
else echo "  catalog : $CATALOG" >&2; fi
# `if` blocks, not `[ ... ] && echo`: an AND-list whose test is false is the script's last command
# and leaves its exit status at 1, so a binding that builds no libmeos and no jar — every non-JVM
# consumer, MobilityDuck among them — reported failure from a refresh that had just succeeded.
if [ -n "$LIBMEOS" ]; then echo "  libmeos : $LIBMEOS" >&2; fi
if [ -n "$JAR" ]; then echo "  jmeos   : $JAR ($JMEOS_COORDS)" >&2; fi
