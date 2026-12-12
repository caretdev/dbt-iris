"""What the connected IRIS server accepts, asked once per server and cached.

Two capabilities change what the adapter does:

- ``merge``: whether the server accepts ``MERGE INTO``. The merge strategy uses it when present
  and an UPDATE plus INSERT otherwise.
- ``recursive_cte``: whether the server accepts ``WITH RECURSIVE``. A statement that uses it on
  a server that does not is refused before it runs, with a message naming the capability.

Releases before 2026.1 also refuse or mishandle some CTEs that dbt writes.
That is not probed: a CTE statement that fails there in one of the known ways is reported with a
message naming the release and the 2026.1 floor (``check_cte_failure``).

The probes have no side effects: the MERGE probe targets a table that does not exist, so a
server that understands MERGE answers "table not found" and one that does not answers with a
syntax error.
"""
import re
import threading
from typing import Callable, Dict, Optional, Tuple

from dbt_common.exceptions import DbtRuntimeError

_PROBE_TABLE = "DBT_IRIS_CAPABILITY_PROBE_NO_SUCH_TABLE"
MERGE_PROBE = (
    f"MERGE INTO {_PROBE_TABLE} t USING (SELECT 1 AS id) s ON t.id = s.id "
    "WHEN NOT MATCHED THEN INSERT (id) VALUES (s.id)"
)
RECURSIVE_PROBE = (
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 2) SELECT n FROM r"
)

# SQLCODEs that mean the server did not understand the statement at all
_SYNTAX_SQLCODES = {-1, -25, -51}
_SQLCODE = re.compile(r"SQLCODE:\s*<(-?\d+)>")
_RECURSIVE = re.compile(r"\bwith\s+recursive\b", re.IGNORECASE)
# String literals, -- line comments and /* block */ comments, in one pass so that a comment
# marker inside a string (or a quote inside a comment) is read correctly.
_LITERALS_AND_COMMENTS = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.DOTALL)

RECURSIVE_REFUSED = (
    "This IRIS server{version} does not accept WITH RECURSIVE (recursive common table "
    "expressions), and this model uses one. Rewrite the model without recursion (see "
    '"Recursive CTEs" in the dbt-iris docs for a pattern), or run it on an IRIS release that '
    "supports recursive CTEs."
)
CTE_NEEDS_2026_1 = (
    "IRIS {version} could not run this statement because of a WITH clause (a common table "
    "expression) in it or in a view it reads. IRIS releases before 2026.1 refuse or mishandle "
    "some CTEs, and dbt writes most views and every ephemeral model with one. dbt-iris needs IRIS "
    "2026.1 or later. The IRIS error was: {error}"
)
# The name of each CTE: after WITH [RECURSIVE] or a comma, a name, an optional column list, AS (
_CTE_NAME = re.compile(
    r'(?:\bwith(?:\s+recursive)?|,)\s*("[^"]+"|\w+)\s*(?:\([^()]*\)\s*)?as\s*\(', re.IGNORECASE
)
_NOT_FOUND_TABLE = re.compile(r"Table '(?:[^'.]+\.)?([^'.]+)' not found", re.IGNORECASE)
_FIRST_CTE_RELEASE = (2026, 1)
_ZVERSION = re.compile(r"\)\s+(\d{4}\.\d[\w.]*\s+\(Build\s+\w+\))")


def sqlcode(exc: BaseException) -> Optional[int]:
    m = _SQLCODE.search(str(exc))
    return int(m.group(1)) if m else None


def _run(handle, sql: str, fetch: bool) -> None:
    cursor = handle.cursor()
    try:
        cursor.execute(sql)
        if fetch:
            cursor.fetchall()
    finally:
        try:
            cursor.close()
        except Exception:
            pass


# A probe error without an SQLCODE (connection lost, timeout) says nothing about the server, so
# the probes raise it instead of answering, and supports() does not cache it.


def probe_merge(handle) -> bool:
    try:
        _run(handle, MERGE_PROBE, fetch=False)
    except Exception as e:
        code = sqlcode(e)
        if code is None:
            raise
        return code not in _SYNTAX_SQLCODES
    return True


def probe_recursive_cte(handle) -> bool:
    try:
        _run(handle, RECURSIVE_PROBE, fetch=True)
    except Exception as e:
        if sqlcode(e) is None:
            raise
        return False
    return True


PROBES: Dict[str, Callable] = {"merge": probe_merge, "recursive_cte": probe_recursive_cte}

ServerKey = Tuple[str, int, str]
_cache: Dict[ServerKey, Dict[str, bool]] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _versions.clear()


def supports(key: ServerKey, handle, name: str) -> bool:
    probe = PROBES[name]
    with _lock:
        known = _cache.get(key, {})
        if name in known:
            return known[name]
    result = probe(handle)
    with _lock:
        _cache.setdefault(key, {})[name] = result
    return result


def parse_zversion(zversion: str) -> Optional[str]:
    """'IRIS for UNIX (...) 2026.2 (Build 221U) Fri ...' -> '2026.2 (Build 221U)'."""
    m = _ZVERSION.search(zversion or "")
    return m.group(1) if m else None


_RELEASE = re.compile(r"^(\d{4})\.(\d+)")


def release(version: Optional[str]) -> Optional[Tuple[int, int]]:
    """'2026.3.0L (Build 196U)' -> (2026, 3); None when the version is unknown."""
    m = _RELEASE.match(version or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


_versions: Dict[ServerKey, str] = {}


def server_version(key: ServerKey, handle) -> Optional[str]:
    """The server's version for messages, read once per server; None if it cannot be read."""
    with _lock:
        if key in _versions:
            return _versions[key]
    try:
        cursor = handle.cursor()
        try:
            cursor.execute("SELECT $ZVERSION")
            version = parse_zversion(cursor.fetchone()[0])
        finally:
            cursor.close()
    except Exception:
        return None
    if version is not None:
        with _lock:
            _versions[key] = version
    return version


def uses_recursive_cte(sql: str) -> bool:
    return bool(_RECURSIVE.search(_LITERALS_AND_COMMENTS.sub(" ", sql)))


def check_statement(
    sql: str, ask: Callable[[str], bool], describe: Optional[Callable[[], Optional[str]]] = None
) -> None:
    """Refuse a statement the server cannot run, before sending it."""
    if uses_recursive_cte(sql) and not ask("recursive_cte"):
        version = describe() if describe else None
        raise DbtRuntimeError(
            RECURSIVE_REFUSED.format(version=f" (IRIS {version})" if version else "")
        )


def cte_names(sql: str) -> set:
    """The upper-cased names of the CTEs a statement defines, ignoring literals and comments."""
    masked = _LITERALS_AND_COMMENTS.sub(" ", sql)
    return {m.group(1).strip('"').upper() for m in _CTE_NAME.finditer(masked)}


def _cte_signature(exc: BaseException, names: set) -> bool:
    """Whether an IRIS error is one of the ways releases before 2026.1 fail on a CTE."""
    code, text = sqlcode(exc), str(exc)
    if code == -382:
        return True  # 2025.1: "CTE '...' defined more than once", also from a view's CTE
    if code == -1:
        return bool(names) and "WITH found" in text  # 2024.3, 2025.2, 2025.3: CREATE VIEW AS WITH
    if code == -30:  # 2024.1: CTE name looked up as a table
        m = _NOT_FOUND_TABLE.search(text)
        return m is not None and m.group(1).upper() in names
    return False


def check_cte_failure(sql: str, exc: BaseException, describe: Callable[[], Optional[str]]) -> None:
    """Re-raise a CTE failure on IRIS before 2026.1 with a message naming the release.

    Called with the error a statement raised. Returns, leaving the caller to raise the original
    error, unless the error is a known CTE failure (all but one kind need the statement to
    define a CTE) and the server release is known and earlier than 2026.1.
    """
    if not _cte_signature(exc, cte_names(sql)):
        return
    version = describe()
    found = release(version)
    if found is None or found >= _FIRST_CTE_RELEASE:
        return
    raise DbtRuntimeError(CTE_NEEDS_2026_1.format(version=version, error=exc)) from exc
