"""ODBC adapter with parameter binding and schema introspection.

NOTE: ComOnlyAdapterMixin has been removed per plan 002.
Unsupported operations raise BackendCapabilityMismatchError directly.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import pyodbc

from ..errors import BackendCapabilityMismatchError, strip_password
from ..models import (
    DatabaseStatistics,
    FieldInfo,
    ForeignKeyInfo,
    GenerateSqlResult,
    IndexInfo,
    QueryResult,
    TableInfo,
    WriteResult,
)
from .crud_sql import build_delete, build_insert, build_update
from .odbc_schema_reader import OdbcSchemaReader
from .sql_generator import JetSqlGenerator

# Pooling applies to the whole process and makes Access's own ODBC links fail in it.
pyodbc.pooling = False

logger = logging.getLogger(__name__)

#: ODBC SQL type names from SQLColumns → the DAO type names JetSqlGenerator maps.
_ODBC_TO_JET_TYPE: dict[str, str] = {
    "BIT": "Boolean",
    "TINYINT": "Byte",
    "SMALLINT": "Integer",
    "INTEGER": "Long Integer",
    "BIGINT": "Long Integer",
    "COUNTER": "Long Integer",
    "REAL": "Single",
    "FLOAT": "Double",
    "DOUBLE": "Double",
    "DECIMAL": "Decimal",
    "NUMERIC": "Decimal",
    "CURRENCY": "Currency",
    "MONEY": "Currency",
    "DATETIME": "Date/Time",
    "DATE": "Date/Time",
    "TIME": "Date/Time",
    "VARCHAR": "Text",
    "NVARCHAR": "Text",
    "CHAR": "Text",
    "LONGVARCHAR": "Memo",
    "LONGCHAR": "Memo",
    "MEMO": "Memo",
    "BINARY": "Binary",
    "VARBINARY": "Binary",
    "LONGVARBINARY": "Binary",
    "LONGBINARY": "Binary",
    "GUID": "GUID",
    "UNIQUEIDENTIFIER": "GUID",
}


def _odbc_field_to_jet(field: FieldInfo) -> FieldInfo:
    """Translate one ODBC SQLColumns field into the DAO-compatible DDL model."""
    raw_type = field.type.upper()
    return FieldInfo(
        name=field.name,
        type=_ODBC_TO_JET_TYPE.get(raw_type, field.type),
        size=field.size,
        required=field.required,
        allow_zero_length=field.allow_zero_length,
        default_value=field.default_value,
        is_autoincrement=raw_type == "COUNTER",
    )


class OdbcAdapter:
    """ODBC backend for cross-platform Access connectivity.

    Uses parameter binding (?, ?,) for SELECT/CRUD operations.
    Schema introspection via SQLTables/SQLColumns.
    """

    CAN_READ = True
    CAN_WRITE = True
    CAN_INTROSPECT = True
    # Declares that ``connect`` accepts ``readonly`` so a read-only session can open the
    # driver handle in read-only access mode. Backends without this flag keep their
    # existing connect signature and call shape unchanged.
    SUPPORTS_READONLY_CONNECT = True

    def __init__(self, db_path: str) -> None:
        """Initialize an ODBC adapter for the specified database path."""
        self._db_path = db_path
        self._password = ""
        self._conn: Any = None
        self._connected = False
        self._schema_reader: OdbcSchemaReader | None = None

    @staticmethod
    def _connection_string(target: str, password: str) -> str:
        """Build the Access ODBC connect string from a target path and credential."""
        conn_str_parts = [f"DBQ={target}"]
        if password:
            conn_str_parts.append(f"PWD={password}")
        conn_str_parts.append("DRIVER={Microsoft Access Driver (*.mdb, *.accdb)}")
        return ";".join(conn_str_parts)

    def connect(self, db_path: str | None = None, password: str = "", readonly: bool = False) -> None:
        """Open an ODBC connection to the Access database.

        ``readonly=True`` opens the driver handle in read-only access mode (pyodbc's
        ``readonly`` sets SQL_ATTR_ACCESS_MODE), so a read-only session cannot write
        even if a statement slips past the application-level guard. A writable session
        keeps the previous call exactly: no ``readonly`` argument is passed.
        """
        target = db_path if db_path is not None else self._db_path
        conn_str = self._connection_string(target, password)
        connect_kwargs: dict[str, Any] = {}
        if readonly:
            connect_kwargs["readonly"] = True

        try:
            self._conn = pyodbc.connect(conn_str, **connect_kwargs)
            self._connected = True
            # Record the open target and credential so the inspection-only read-only
            # open can reuse exactly what the session opened, without re-resolving.
            self._db_path = target
            self._password = password
        except Exception:
            self._connected = False
            raise

    def open_readonly_inspection_connection(self) -> Any:
        """Open a fresh engine-level read-only ODBC connection for documentation inspection.

        Additive and isolated: it opens a new handle from the target and credential
        recorded by ``connect`` and leaves this adapter's own CRUD connection untouched,
        so the session's normal write-tool connection keeps working. The caller owns the
        returned handle and closes it. There is no writable fallback: ``readonly=True``
        sets the driver's access mode to read-only at the engine level, and a driver that
        cannot honour it raises instead of silently opening a writable handle.
        """
        if not self._connected or self._conn is None:
            msg = "ODBC inspection requires an open adapter connection"
            raise RuntimeError(msg)
        return pyodbc.connect(self._connection_string(self._db_path, self._password), readonly=True)

    def disconnect(self) -> None:
        """Close the ODBC connection."""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        self._connected = False
        self._password = ""

    @property
    def connected(self) -> bool:
        """Return the lifecycle protocol connection state."""
        return self._connected

    def is_connected(self) -> bool:
        """Return whether the ODBC connection is open."""
        return self.connected

    @property
    def connection(self) -> Any:
        """Return the adapter-owned CRUD connection.

        The adapter keeps ownership: callers must not close or mutate the connection,
        and the handle is only valid while ``connected`` is True. Documentation
        inspection does not use this handle; it opens its own read-only connection
        through ``open_readonly_inspection_connection``.
        """
        return self._conn

    def compact_repair(self, path: str, mode: str) -> dict[str, Any]:
        """Reject compact and repair because ODBC does not provide DAO support."""
        msg = (
            "Compact/repair requires the access (COM) backend; "
            "ODBC does not support DAO DBEngine.CompactDatabase."
        )
        raise NotImplementedError(msg)

    # ------------------------------------------------------------------ #
    # Parameterized CRUD
    # ------------------------------------------------------------------ #

    def execute_query(self, sql: str, params: Any = None, limit: int | None = None) -> QueryResult:
        """Execute a SELECT with parameter binding and an optional row limit.

        ``None`` or an empty sequence runs ``sql`` with no bind arguments; a
        non-empty sequence binds each value (a ``None`` element binds as NULL).
        """
        if not self._connected or self._conn is None:
            return QueryResult(success=False, rows=[], count=0, columns=[], error="Not connected")

        try:
            query_sql = sql
            if limit is not None:
                select_prefix = re.match(
                    r"^(\s*SELECT\s+(?:DISTINCT\s+)?)(?!DISTINCTROW\b|ALL\b)",
                    sql,
                    re.IGNORECASE,
                )
                if select_prefix is not None:
                    query_sql = (
                        f"{select_prefix.group(1)}TOP {limit} "
                        f"{sql[select_prefix.end():]}"
                    )
            cursor = self._conn.cursor()
            if params:
                cursor.execute(query_sql, params)
            else:
                cursor.execute(query_sql)
            rows = cursor.fetchall()
            columns = [desc[0] for desc in cursor.description] if cursor.description else []
            results = [dict(zip(columns, row)) for row in rows]
            if limit is not None:
                results = results[:limit]
            cursor.close()
            return QueryResult(success=True, rows=results, count=len(results), columns=columns)
        except Exception as e:
            return QueryResult(success=False, rows=[], count=0, columns=[], error=strip_password(str(e)))

    def insert_data(self, table_name: str, data: dict | list[dict]) -> WriteResult:
        """Insert rows with ? parameter binding."""
        if not self._connected or self._conn is None:
            return WriteResult(success=False, error="Not connected", affected=0)

        try:
            cursor = self._conn.cursor()
            rows = data if isinstance(data, list) else [data]
            total = 0
            for row in rows:
                sql, vals = build_insert(table_name, row)
                cursor.execute(sql, vals)
                total += cursor.rowcount
            self._conn.commit()
            cursor.close()
            return WriteResult(success=True, affected=total)
        except Exception as e:
            self._conn.rollback()
            return WriteResult(success=False, error=strip_password(str(e)), affected=0)

    def update_data(
        self,
        table_name: str,
        set_dict: dict,
        where_dict: dict | None = None,
    ) -> WriteResult:
        """Update rows with ? parameter binding."""
        if not self._connected or self._conn is None:
            return WriteResult(success=False, error="Not connected", affected=0)

        try:
            sql, vals = build_update(table_name, set_dict, where_dict)
            cursor = self._conn.cursor()
            cursor.execute(sql, vals)
            self._conn.commit()
            affected = cursor.rowcount
            cursor.close()
            return WriteResult(success=True, affected=affected)
        except Exception as e:
            self._conn.rollback()
            return WriteResult(success=False, error=strip_password(str(e)), affected=0)

    def delete_data(self, table_name: str, where_dict: dict | None = None) -> WriteResult:
        """Delete rows with ? parameter binding."""
        if not self._connected or self._conn is None:
            return WriteResult(success=False, error="Not connected", affected=0)

        try:
            sql, vals = build_delete(table_name, where_dict)
            cursor = self._conn.cursor()
            cursor.execute(sql, vals)
            self._conn.commit()
            affected = cursor.rowcount
            cursor.close()
            return WriteResult(success=True, affected=affected)
        except Exception as e:
            self._conn.rollback()
            return WriteResult(success=False, error=strip_password(str(e)), affected=0)

    # ------------------------------------------------------------------ #
    # Schema introspection via SQLTables/SQLColumns
    # ------------------------------------------------------------------ #

    def get_tables(self) -> list[TableInfo]:
        """Return user tables and their columns via SQLTables and SQLColumns."""
        if not self._connected or self._conn is None:
            return []

        tables: list[TableInfo] = []
        for name in self._query_table_list("TABLE"):
            fields = [
                FieldInfo(
                    name=column["name"],
                    type=column["type"],
                    size=column["size"] or 0,
                    required=column["nullable"] is False,
                )
                for column in self.get_columns(name)
            ]
            primary_key = [
                column
                for index in self.get_indexes(name)
                if index.is_primary
                for column in index.columns
            ]
            tables.append(TableInfo(name=name, fields=fields, primary_key=primary_key))
        return tables

    def get_system_tables(self) -> list:
        """Return system tables via SQLTables."""
        if not self._connected or self._conn is None:
            return []
        return self._query_table_list("SYSTEM TABLE")

    def get_queries(self) -> list:
        """Return saved queries via SQLTables."""
        if not self._connected or self._conn is None:
            return []
        return self._query_table_list("VIEW")

    def get_columns(self, table_name: str) -> list:
        """Return column metadata via SQLColumns."""
        if not self._connected or self._conn is None:
            return []

        try:
            cursor: Any = self._conn.cursor()
            cursor.columns(table=table_name)
            rows = cursor.fetchall()
            cursor.close()
            return [
                {
                    "name": row.column_name,
                    "type": row.type_name,
                    "size": row.column_size,
                    "nullable": row.nullable == 1 if row.nullable in (0, 1) else None,
                }
                for row in rows
            ]
        except Exception:
            return []

    def get_indexes(self, table_name: str) -> list[IndexInfo]:
        """Return index metadata via SQLStatistics + SQLPrimaryKeys.

        Best-effort — returns ``[]`` on any failure.
        """
        if not self._connected or self._conn is None:
            return []

        indexes: list[IndexInfo] = []

        # SQLStatistics — NON_UNIQUE=0 means unique index
        try:
            cursor = self._conn.cursor()
            cursor.statistics(table=table_name)
            for row in cursor.fetchall():
                if getattr(row, "column_name", None) is None:
                    continue
                index_name = getattr(row, "index_name", "") or ""
                column_name = getattr(row, "column_name", "") or ""
                non_unique = getattr(row, "non_unique", None)
                is_unique = False if non_unique is None else not bool(non_unique)
                is_primary = is_unique and index_name.casefold() == "primarykey"
                if column_name:
                    indexes.append(
                        IndexInfo(
                            name=index_name,
                            columns=[column_name],
                            is_unique=is_unique,
                            is_primary=is_primary,
                            ignore_nulls=False,
                        )
                    )
            cursor.close()
        except Exception:
            pass

        # SQLPrimaryKeys — synthesize a PK IndexInfo
        try:
            cursor = self._conn.cursor()
            cursor.primaryKeys(table=table_name)
            pk_cols: list[str] = []
            pk_index_name = f"PK_{table_name}"
            for row in cursor.fetchall():
                col = getattr(row, "column_name", None)
                if col:
                    pk_cols.append(col)
            cursor.close()
            if pk_cols and not any(index.is_primary for index in indexes):
                indexes.append(
                    IndexInfo(
                        name=pk_index_name,
                        columns=pk_cols,
                        is_unique=True,
                        is_primary=True,
                        ignore_nulls=False,
                    )
                )
        except Exception:
            pass

        return indexes

    def get_relationships(self) -> list:
        """Return foreign key relationships from MSysRelationships.

        Best-effort — degrades to ``[]`` when MSysRelationships is
        hidden or inaccessible.
        """
        if not self._connected or self._conn is None:
            return []

        if self._schema_reader is None:
            self._schema_reader = OdbcSchemaReader(self._conn, logger)

        return self._schema_reader.get_relationships()

    def _query_table_list(self, table_type: str) -> list:
        """Query SQLTables for tables of a given type."""
        try:
            cursor: Any = self._conn.cursor()
            cursor.tables(tableType=table_type)
            rows = cursor.fetchall()
            cursor.close()
            return [row.table_name for row in rows if row.table_name]
        except Exception:
            return []

    # ------------------------------------------------------------------ #
    # Schema write operations (not supported via ODBC for Access)
    # ------------------------------------------------------------------ #

    def create_table(
        self, table_name: str, columns: list[dict], primary_key: list[str] | None = None
    ) -> dict:
        """Reject table creation because ODBC does not support Access DDL here."""
        msg = (
            "ODBC backend does not support CREATE TABLE. "
            "Use DAO or COM backend for DDL operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def delete_table(self, table_name: str) -> dict:
        """Reject table deletion because ODBC does not support Access DDL here."""
        msg = (
            "ODBC backend does not support DROP TABLE. "
            "Use DAO or COM backend for DDL operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def alter_table(self, table_name: str, operations: list[dict]) -> dict:
        """Reject table alteration because ODBC does not support Access DDL here."""
        msg = (
            "ODBC backend does not support ALTER TABLE. "
            "Use DAO or COM backend for DDL operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def create_index(self, table_name: str, index_name: str, columns: list[str], **kwargs) -> dict:
        """Reject index creation because ODBC does not support Access DDL here."""
        msg = (
            "ODBC backend does not support CREATE INDEX. "
            "Use DAO or COM backend for DDL operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def drop_index(self, table_name: str, index_name: str) -> dict:
        """Reject index deletion because ODBC does not support Access DDL here."""
        msg = (
            "ODBC backend does not support DROP INDEX. "
            "Use DAO or COM backend for DDL operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def create_linked_table(self, name: str, source_table: str, connect_string: str) -> dict:
        """Reject linked-table creation because ODBC does not support it."""
        msg = (
            "ODBC backend does not support linked tables. "
            "Use DAO backend for linked table operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def refresh_linked_table(self, name: str, connect_string: str | None = None) -> dict:
        """Reject linked-table refresh because ODBC does not support it."""
        msg = (
            "ODBC backend does not support linked tables. "
            "Use DAO backend for linked table operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def recreate_linked_table(self, name: str, source_table: str, connect_string: str) -> dict:
        """Reject linked-table recreation because ODBC does not support it."""
        msg = (
            "ODBC backend does not support linked tables. "
            "Use DAO backend for linked table operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def unlink_table(self, name: str) -> dict:
        """Reject linked-table removal because ODBC does not support it."""
        msg = (
            "ODBC backend does not support linked tables. "
            "Use DAO backend for linked table operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def get_linked_tables(self) -> dict:
        """Reject linked-table listing because ODBC does not support it."""
        msg = (
            "ODBC backend does not support linked tables. "
            "Use DAO backend for linked table operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def create_relationship(self, **kwargs) -> dict:
        """Reject relationship creation because ODBC does not support it."""
        msg = (
            "ODBC backend does not support relationships. "
            "Use DAO or COM backend for relationship operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def delete_relationship(self, **kwargs) -> dict:
        """Reject relationship deletion because ODBC does not support it."""
        msg = (
            "ODBC backend does not support relationships. "
            "Use DAO or COM backend for relationship operations."
        )
        raise BackendCapabilityMismatchError(msg)

    def get_database_properties(self, names: list[str] | None = None) -> dict:
        """Return database properties, which are unavailable through ODBC."""
        return {}

    def set_database_property(self, name: str, value: str, type: str | None = None) -> bool:
        """Reject database property changes because ODBC does not support them."""
        msg = "ODBC backend does not support database properties."
        raise BackendCapabilityMismatchError(msg)

    def create_database(self, path: str) -> bool:
        """Reject database creation because ODBC does not provide it."""
        msg = (
            "ODBC backend cannot create databases. "
            "Use DAO backend with COM dispatcher for database creation."
        )
        raise BackendCapabilityMismatchError(msg)

    def create_query(self, name: str, sql: str) -> dict:
        """Reject saved-query creation because ODBC does not support it."""
        msg = (
            "ODBC backend does not support saved queries. "
            "Use DAO backend for query management."
        )
        raise BackendCapabilityMismatchError(msg)

    def set_query_sql(self, name: str, sql: str) -> dict:
        """Reject saved-query updates because ODBC does not support them."""
        msg = (
            "ODBC backend does not support saved queries. "
            "Use DAO backend for query management."
        )
        raise BackendCapabilityMismatchError(msg)

    def delete_query(self, name: str) -> dict:
        """Reject saved-query deletion because ODBC does not support it."""
        msg = (
            "ODBC backend does not support saved queries. "
            "Use DAO backend for query management."
        )
        raise BackendCapabilityMismatchError(msg)

    def get_object_metadata(self, object_name: str) -> dict:
        """Return object metadata, which is unavailable through ODBC."""
        return {}

    def get_table_schema_plan(self) -> tuple:
        """Return the unavailable ODBC table schema plan sentinel."""
        return ([], "unknown")

    def generate_sql(self, output_path: str) -> GenerateSqlResult:
        """Generate Jet SQL DDL from ODBC catalog metadata.

        Tables and columns come from SQLTables/SQLColumns. Primary keys come from
        SQLPrimaryKeys when supported, or Access's unique SQLStatistics index
        named ``PrimaryKey``. Access ODBC cannot expose foreign keys
        (SQLForeignKeys is unsupported and MSysRelationships is unreadable), so
        no FOREIGN KEY constraints are emitted when get_relationships() is empty.
        """
        if not self._connected or self._conn is None:
            return GenerateSqlResult(success=False, error="Not connected")

        try:
            tables: list[TableInfo] = []
            for table in self.get_tables():
                tables.append(
                    TableInfo(
                        name=table.name,
                        fields=[_odbc_field_to_jet(field) for field in table.fields],
                        primary_key=list(table.primary_key),
                    )
                )
            relationships = self.get_relationships()
            foreign_keys = [
                ForeignKeyInfo(
                    name=relationship.name,
                    columns=list(relationship.columns),
                    foreign_table=relationship.foreign_table,
                    foreign_columns=list(relationship.foreign_columns),
                )
                for relationship in relationships
                if relationship.columns and relationship.foreign_columns
            ]
            statements = JetSqlGenerator(tables, relationships, foreign_keys).generate()
            content = "\n".join(statements) + "\n"
            with Path(output_path).open("w", encoding="utf-8") as f:
                f.write(content)
            return GenerateSqlResult(
                success=True,
                path=output_path,
                statements=len(statements),
                tables=len(tables),
            )
        except Exception as e:
            return GenerateSqlResult(success=False, error=strip_password(str(e)))

    def get_database_statistics(self) -> DatabaseStatistics:
        """Return statistics derivable through ODBC, using DAO's result model.

        ODBC cannot inspect Access forms, reports, macros, modules, or the
        Access application version; those model fields use their unavailable
        zero/empty semantics. File metadata and table/query counts are read
        directly from the database path and ODBC catalog.
        """
        objects = {
            "tables": len(self._query_table_list("TABLE")) if self._connected else 0,
            "queries": len(self._query_table_list("VIEW")) if self._connected else 0,
            "forms": 0,
            "reports": 0,
            "macros": 0,
            "modules": 0,
        }
        file_info: dict[str, Any] = {"name": "", "size_bytes": 0, "modified": ""}
        path = Path(self._db_path)
        try:
            if path.exists():
                stat = path.stat()
                file_info = {
                    "name": str(path),
                    "size_bytes": stat.st_size,
                    "modified": str(stat.st_mtime),
                }
        except OSError:
            pass

        return DatabaseStatistics(
            success=True,
            objects=objects,
            file=file_info,
            system={"access_version": "", "com_available": False},
        )

    def execute_raw_sql(self, sql: str) -> int:
        """Reject raw SQL execution because this adapter exposes parameterized operations."""
        msg = "ODBC backend execute_raw_sql is not supported."
        raise BackendCapabilityMismatchError(msg)

    def execute_script(self, sql_script: str) -> dict:
        """Reject SQL script execution via ODBC."""
        msg = "ODBC backend execute_script is not supported."
        raise BackendCapabilityMismatchError(msg)

    def export_data(self, sql: str, file_path: str, format: str = "csv", **options) -> dict:
        """Return the unsupported ODBC export result."""
        return {"success": False, "error": "Export not supported via ODBC"}

    # ------------------------------------------------------------------ #
    # Versioning stubs (COM-only — SaveAsText / LoadFromText / VBE)
    # ------------------------------------------------------------------ #

    def compile_vba(self) -> dict:
        """Reject VBA compilation because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def export_form_to_text(self, form_name: str) -> str:
        """Reject form export because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def import_form_from_text(self, form_name: str, text_data: str) -> bool:
        """Reject form import because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def export_report_to_text(self, report_name: str) -> str:
        """Reject report export because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def import_report_from_text(self, report_name: str, text_data: str) -> bool:
        """Reject report import because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def export_macro_to_text(self, macro_name: str) -> str:
        """Reject macro export because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def import_macro_from_text(self, macro_name: str, text_data: str) -> bool:
        """Reject macro import because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def export_query_to_text(self, query_name: str) -> str:
        """Reject query export because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def import_query_from_text(self, query_name: str, text_data: str) -> bool:
        """Reject query import because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def export_module_to_text(self, module_name: str) -> str:
        """Reject module export because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)

    def import_module_from_text(self, module_name: str, code: str) -> bool:
        """Reject module import because it requires COM automation."""
        msg = "Versioning operations require COM automation; use the access backend."
        raise NotImplementedError(msg)
