import re
import time
import importlib
from typing import Optional, Tuple, Any, Type, Union
from contextlib import contextmanager
from dataclasses import dataclass
from dbt.exceptions import DbtRuntimeError
from dbt.adapters.exceptions import FailedToConnectError
from dbt.adapters.contracts.connection import Credentials
from dbt.adapters.contracts.connection import Connection, AdapterResponse
from dbt.adapters.events.logging import AdapterLogger
from dbt.adapters.sql import SQLConnectionManager
from dbt_common.events.functions import fire_event
from dbt.adapters.events.types import ConnectionUsed, SQLQuery, SQLQueryStatus
from dbt_common.helper_types import Port

from dbt.adapters.iris import capabilities
from dbt.adapters.iris import group_by_numbers
from dbt.adapters.iris import union_types
from mashumaro.jsonschema.annotations import Maximum, Minimum
from typing_extensions import Annotated

logger = AdapterLogger("iris")

# Another process compiling the same class (two dbt runs replacing one view or table at once)
# makes DDL fail with ERROR #5864 "... open for editing" or #5803 "failed to acquire exclusive
# lock". Those statements are retried with backoff.
_LOCK_RETRIES = 10
_LOCK_ERRORS = ("ERROR #5864", "ERROR #5803", "open for editing")
# While another process drops and recompiles a view's class, DDL on it can also see the class
# missing for a moment (IRIS 2026.2).
_TRANSIENT_DDL_ERRORS = ("ERROR #5351",)
_DDL = re.compile(r"^\s*(/\*.*?\*/\s*)*(create|drop|alter)\b", re.IGNORECASE | re.DOTALL)
# IRIS's adaptive mode tunes a table the first time it is queried, and a background worker then
# regenerates the table's stale cached queries while holding their metadata lock. A Prepare in
# that window fails with SQLCODE -114 (IRIS 2026.1 to 2026.3). The statement never ran, so any
# statement is safe to send again.
_PREPARE_LOCK_TIMEOUT = "Lock Timeout attempting to acquire shared lock on Cached Query metadata"


def _is_class_lock_conflict(exc: BaseException, sql: str = "") -> bool:
    text = str(exc)
    if any(marker in text for marker in _LOCK_ERRORS) or _PREPARE_LOCK_TIMEOUT in text:
        return True
    return bool(_DDL.match(sql)) and any(marker in text for marker in _TRANSIENT_DDL_ERRORS)


def _server_key(connection):
    c = connection.credentials
    return (c.hostname, int(c.port), c.database)


def _dbapi():
    return importlib.import_module("iris.dbapi")


def _describe(handle, sql: str):
    """The cursor description of a zero-row query, or None if IRIS cannot run it."""
    try:
        cursor = handle.cursor()
        try:
            cursor.execute(sql)
            return cursor.description
        finally:
            cursor.close()
    except Exception as e:
        logger.debug(f"dbt-iris: could not describe a UNION branch: {e}")
        return None


def connect(credentials):
    """A new driver connection for the profile's credentials."""
    return _dbapi().connect(
        hostname=credentials.hostname,
        port=credentials.port,
        namespace=credentials.database,
        username=credentials.username,
        password=credentials.password,
    )


@dataclass
class IRISCredentials(Credentials):
    hostname: str
    username: str
    password: str
    port: Annotated[Port, Minimum(0), Maximum(65535)]
    application_name: Optional[str] = "dbt"

    _ALIASES = {
        "namespace": "database",
        "host": "hostname",
        "server": "hostname",
        "pass": "password",
        "user": "username",
    }

    @property
    def type(self) -> str:
        """Return name of adapter."""
        return "iris"

    @property
    def unique_field(self):
        """
        Hashed and included in anonymous telemetry to track adapter adoption.
        Pick a field that can uniquely identify one team/organization building with this adapter
        """
        return self.hostname

    def _connection_keys(self):
        """
        List of keys to display in the `dbt debug` output.
        """
        return (
            "hostname",
            "port",
            "database",
            "username",
            "schema",
            "application_name",
        )


class IRISConnectionManager(SQLConnectionManager):
    TYPE = "iris"

    @contextmanager
    def exception_handler(self, sql: str):
        """
        Returns a context manager, that will handle exceptions raised
        from queries, catch, log, and raise dbt exceptions it knows how to handle.
        """
        try:
            yield
        except Exception as exc:
            logger.debug("Error running SQL: {}".format(sql))
            logger.debug(str(exc))
            logger.debug("Rolling back transaction.")
            self.rollback_if_open()
            if isinstance(exc, DbtRuntimeError):
                # during a sql query, an internal to dbt exception was raised.
                # this sounds a lot like a signal handler and probably has
                # useful information, so raise it without modification.
                raise
            raise DbtRuntimeError(str(exc))

    @classmethod
    def open(cls, connection):
        if connection.state == "open":
            logger.debug("Connection is already open, skipping open.")
            return connection

        try:
            connection.handle = connect(connection.credentials)
            connection.state = "open"
        except Exception as e:
            raise FailedToConnectError(str(e))

        return connection

    @classmethod
    def get_response(cls, cursor) -> AdapterResponse:
        """
        Gets a cursor object and returns adapter-specific information
        about the last executed command generally a AdapterResponse ojbect
        that has items such as code, rows_affected,etc. can also just be a string ex. "OK"
        if your cursor does not offer rich metadata.
        """
        code = "SUCCESS"
        num_rows = 0

        if cursor is not None and cursor.rowcount is not None:
            num_rows = cursor.rowcount

        return AdapterResponse(
            _message="{} {}".format(code, num_rows), rows_affected=num_rows, code=code
        )

    def cancel(self, connection):
        """
        Gets a connection object and attempts to cancel any ongoing queries.
        """
        connection.handle.close()

    def add_begin_query(self):
        return self.add_query("START TRANSACTION", auto_begin=False)

    def add_query(
        self,
        sql: str,
        auto_begin: bool = True,
        bindings: Optional[Any] = None,
        abridge_sql_log: bool = False,
        retryable_exceptions: Tuple[Type[Exception], ...] = tuple(),
        retry_limit: int = 1,
    ) -> Tuple[Connection, Any]:
        connection = self.get_thread_connection()
        if auto_begin and connection.transaction_open is False:
            self.begin()
        fire_event(ConnectionUsed(conn_type=self.TYPE, conn_name=connection.name))

        with self.exception_handler(sql):
            if abridge_sql_log:
                log_sql = "{}...".format(sql[:512])
            else:
                log_sql = sql

            fire_event(SQLQuery(conn_name=connection.name, sql=log_sql))
            pre = time.time()

            sql = sql.strip()
            if sql.endswith(";"):
                sql = sql[0:-1]

            capabilities.check_statement(
                sql,
                lambda name: capabilities.supports(
                    _server_key(connection), connection.handle, name
                ),
                lambda: capabilities.server_version(_server_key(connection), connection.handle),
            )
            if bindings is None:
                group_by_numbers.check(sql)
                union_types.check(sql, lambda q: _describe(connection.handle, q))
            cursor = connection.handle.cursor()
            many = (
                bindings
                and (isinstance(bindings, list) or isinstance(bindings, tuple))
                and len(bindings) > 0
                and (isinstance(bindings[0], list) or isinstance(bindings[0], tuple))
            )
            for attempt in range(_LOCK_RETRIES + 1):
                try:
                    if many:
                        cursor.executemany(sql, bindings)
                    elif bindings is None:
                        cursor.execute(sql)
                    else:
                        cursor.execute(sql, bindings)
                    break
                except Exception as e:
                    if attempt == _LOCK_RETRIES or not _is_class_lock_conflict(e, sql):
                        capabilities.check_cte_failure(
                            sql,
                            e,
                            lambda: capabilities.server_version(
                                _server_key(connection), connection.handle
                            ),
                        )
                        raise
                    logger.debug(f"dbt-iris: lock held by another process, retry {attempt + 1}")
                    time.sleep(min(0.25 * (2**attempt), 4.0))

            fire_event(
                SQLQueryStatus(
                    status=str(self.get_response(cursor)),
                    elapsed=round((time.time() - pre), 2),
                )
            )

            return connection, cursor

    @classmethod
    def process_results(cls, column_names, rows):
        # intersystems-irispython 5.x returns DataRow proxies bound to the cursor;
        # dbt reads results after the cursor is released. Copy values out first.
        return super().process_results(column_names, [tuple(r) for r in rows])

    @classmethod
    def data_type_code_to_name(cls, type_code: Union[int, str]) -> str:
        if isinstance(type_code, int):
            return _dbapi().SQLType(type_code).name
        return f"unknown type_code {type_code}"
