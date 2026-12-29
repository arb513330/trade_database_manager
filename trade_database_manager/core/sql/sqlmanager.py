# @Time    : 2024/4/15 20:28
# @Author  : YQ Tsui
# @File    : sqlmanager.py
# @Purpose : Core SQL operations

import importlib.util
import re
from collections.abc import Container
from functools import partial, reduce
from typing import Any, Literal
from collections.abc import Callable, Sequence

import pandas as pd
from sqlalchemy import (
    Column,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    and_,
    create_engine,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased, sessionmaker
from sqlalchemy.sql import Executable
from sqlalchemy.types import TypeEngine

from ...config import CONFIG
from ..typedefs import FILTERFIELD_TYPE, QUERYFIELD_TYPE
from .utils import infer_sql_type, reflected_column_types


_MAX_SQL_PARAMS = 65534  # psycopg hard limit is 65535; leave 1 for safety
_MAX_SQL_LITERAL_BYTES = 64 * 1024 * 1024


def _estimate_sql_literal_bytes(value: Any) -> int:
    if value is None:
        return 4
    if isinstance(value, bytes):
        return len(value) * 2 + 4
    if isinstance(value, str):
        return len(value.encode("utf-8")) + value.count("'") + 2
    return len(str(value).encode("utf-8")) + 2


def _insert_on_conflict_update(table, conn, keys, data_iter, indexes):
    data = [dict(zip(keys, row, strict=False)) for row in data_iter]
    stmt = insert(table.table).values(data)
    stmt = stmt.on_conflict_do_update(index_elements=indexes, set_={k: getattr(stmt.excluded, k) for k in keys})
    result = conn.execute(stmt)
    return result.rowcount


def _insert_on_conflict_nothing(table, conn, keys, data_iter):
    data = [dict(zip(keys, row, strict=False)) for row in data_iter]
    stmt = insert(table.table).values(data).on_conflict_do_nothing(index_elements=keys)
    result = conn.execute(stmt)
    return result.rowcount


class SqlManager:
    """
    This class is used to manage SQL operations.

    :ivar sqlalchemy.engine.Engine engine: An instance of the SQLAlchemy Engine class for executing SQL operations.
    :ivar sqlalchemy.orm.Session _session: An instance of the SQLAlchemy Session class for executing SQL operations.
    :ivar sqlalchemy.engine.reflection.Inspector _inspector: An instance of the SQLAlchemy Inspector class for inspecting the database.
    """

    def __init__(self):
        sql_protocol = "postgresql" if importlib.util.find_spec("psycopg") is None else "postgresql+psycopg"
        sqlconnstr = f"{sql_protocol}://{CONFIG['username']}:{CONFIG['password']}@{CONFIG['sqlhost']}:{CONFIG['sqlport']}/{CONFIG['sqldbname']}"
        self.engine = create_engine(sqlconnstr)
        self._session = sessionmaker(bind=self.engine)()  # TODO: is it better to be a class attribute?
        self._inspector = None

    @property
    def inspector(self):
        if self._inspector is None:
            self._inspector = inspect(self.engine)
        return self._inspector

    def _execute(self, sql_executable: str | Executable) -> Any:
        if isinstance(sql_executable, str):
            sql_executable = text(sql_executable)
        with self.engine.begin() as conn:
            return conn.execute(sql_executable)

    @staticmethod
    def _build_conditions_across_tables(tables, filter_fields):
        """Build WHERE conditions for cross-table queries.

        Returns a list of SQLAlchemy BinaryExpression suitable for and_().
        """
        conditions = []
        for table_name, field_dict in filter_fields.items():
            table = tables[table_name]
            for field, values in field_dict.items():
                if isinstance(values, Container) and not isinstance(values, str | bytes):
                    conditions.append(table.columns[field].in_(values))
                else:
                    conditions.append(table.columns[field] == values)
        return conditions

    @staticmethod
    def _build_conditions(table, filter_fields):
        """Build WHERE conditions from filter_fields dict.

        Returns a list of SQLAlchemy BinaryExpression suitable for and_().
        """
        conditions = []
        for field, filter_values in filter_fields.items():
            if isinstance(filter_values, Container) and not isinstance(filter_values, str | bytes):
                conditions.append(table.columns[field].in_(filter_values))
            else:
                conditions.append(table.columns[field] == filter_values)
        return conditions

    @staticmethod
    def _compute_in_field_batch_limit(in_fields: dict[str, Sequence[Any]]) -> int:
        num_in_fields = len(in_fields)
        param_limit = max(1, _MAX_SQL_PARAMS // max(1, num_in_fields))
        if not in_fields:
            return param_limit

        largest_value_bytes = max(
            (_estimate_sql_literal_bytes(value) for values in in_fields.values() for value in values),
            default=1,
        )
        byte_limit = max(1, _MAX_SQL_LITERAL_BYTES // max(1, num_in_fields * largest_value_bytes))
        return max(1, min(param_limit, byte_limit))

    def add_index(self, table_name: str, columns: str | list[str], unique: bool = True):
        """
        Adds an index to a table.

        :param table_name: The name of the table to add the index to.
        :type table_name: str
        :param columns: The column(s) to include in the index. It can be a single column name or a list of column names.
        :type columns: Union[str, list[str]]
        :param unique: Whether the index should enforce unique values. Defaults to True.
        :type unique: bool
        """
        if isinstance(columns, str):
            columns = [columns]

        index_name = f"uix_{table_name}_{'_'.join(columns)}"
        table_meta = MetaData()
        table = Table(table_name, table_meta, autoload_with=self.engine)
        columns = [getattr(table.c, colname) for colname in columns if colname in table.c.keys()]
        index = Index(index_name, *columns, unique=unique)
        index.create(bind=self.engine)

    @staticmethod
    def _estimate_insert_chunk_size(df: pd.DataFrame, chunksize: int) -> int:
        """Reduce the insert batch size when wide values would exceed the SQL size budget."""
        if df.empty or chunksize <= 1:
            return chunksize

        largest_row_bytes = max(
            sum(_estimate_sql_literal_bytes(value) for value in row)
            for row in df.itertuples(index=False, name=None)
        )
        byte_limited_chunksize = max(1, _MAX_SQL_LITERAL_BYTES // max(1, largest_row_bytes))
        return max(1, min(chunksize, byte_limited_chunksize))

    def insert(
        self,
        table_name: str,
        df: pd.DataFrame,
        upsert: bool = True,
        other_unique_index_columns: Sequence[str] = (),
        other_non_unique_index_columns: Sequence[str] = (),
        chunksize: int = 2048,
    ):
        """
        Inserts data into a table.

        :param table_name: The name of the table to insert data into.
        :type table_name: str
        :param df: The data to insert. It should be a DataFrame where the column names match the table columns.
        :type df: pd.DataFrame
        :param upsert: Whether to update the table if the data already exists. Defaults to True.
        :type upsert: bool
        :param other_unique_index_columns: Other columns to enforce unique values on. Defaults to an empty sequence.
        :type other_unique_index_columns: Sequence[str]
        :param other_non_unique_index_columns: Other columns to add non-unique indexes to. Defaults to an empty sequence.
        :type other_non_unique_index_columns: Sequence[str]
        :param chunksize: Maximum number of rows to insert at a time. The batch size is automatically
            reduced when rows are too large for a single SQL statement. Defaults to 2048.
        :type chunksize: int
        :return: The number of rows inserted.
        :rtype: int
        """
        if_exists: Literal["replace", "append"] = "append"
        new_table = not self.inspector.has_table(table_name)
        method = partial(_insert_on_conflict_update, indexes=df.index.names) if upsert and not new_table else None
        dtype = None if new_table else reflected_column_types(self.engine, table_name, df)
        effective_chunksize = self._estimate_insert_chunk_size(df, chunksize)
        num_rows = df.to_sql(
            table_name,
            self.engine,
            if_exists=if_exists,
            index=True,
            index_label=df.index.names,
            dtype=dtype,
            method=method,
            chunksize=effective_chunksize,
        )
        if new_table:
            self.add_index(table_name, df.index.names, unique=True)
            for column in other_unique_index_columns:
                self.add_index(table_name, column, unique=True)
            for column in other_non_unique_index_columns:
                self.add_index(table_name, column, unique=False)
        return num_rows

    def table_exists(self, table_name: str) -> bool:
        """
        Checks if a table exists.

        :param table_name: The name of the table to check for.
        :type table_name: str
        :return: True if the table exists, False otherwise.
        :rtype: bool
        """
        return self.inspector.has_table(table_name)

    def create_table(
        self,
        table_name: str,
        table_columns: list[tuple[str, TypeEngine | type | tuple[type, tuple]]],
        unique_index_columns: Sequence[str] = (),
        primary_key: str | set[str] = None,  # empty string or set of column names
    ):
        """
        Creates a table.

        :param table_name: The name of the table to create.
        :type table_name: str
        :param table_columns: The names of the columns to create with their data types. The keys are the column names and the values are the data types.
        :type table_columns: dict[str, Type]
        :param unique_index_columns: Columns to enforce unique values on. Defaults to an empty sequence.
        :type unique_index_columns: Sequence[str]
        :param primary_key: The primary key(s) of the table. Defaults to an empty set.
        :type primary_key: Union[str, set[str|tuple[str]]]

        """
        table_meta = MetaData()
        columns: list[Column | PrimaryKeyConstraint] = [
            Column(name, infer_sql_type(col_type)) for name, col_type in table_columns
        ]
        if isinstance(primary_key, str) and primary_key != "":
            columns.append(PrimaryKeyConstraint(primary_key))
        elif primary_key:
            columns.append(PrimaryKeyConstraint(*primary_key, name=f"pk_{table_name}"))

        table = Table(table_name, table_meta, *columns)
        table.create(self.engine)
        for column in unique_index_columns:
            self.add_index(table_name, column, unique=True)

    def insert_column(self, table_name: str, column_name: str, column_type: str):
        """
        Inserts a new column into a table.

        :param table_name: The name of the table to insert the column into.
        :type table_name: str
        :param column_name: The name of the new column.
        :type column_name: str
        :param column_type: The data type of the new column. It is a string representation of the data type in PostgreSQL.
        :type column_type: str
        """
        sql_code = f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"
        self._execute(sql_code)

    def delete_column(self, table_name: str, column_name: str):
        """
        Deletes a column from a table.

        :param table_name: The name of the table to delete the column from.
        :type table_name: str
        :param column_name: The name of the column to delete.
        :type column_name: str
        """
        self._execute(f"ALTER TABLE {table_name} DROP COLUMN {column_name}")

    def rename_column(self, table_name: str, old_column_name: str, new_column_name: str):
        """
        Renames a column in a table.

        :param table_name: The name of the table containing the column to rename.
        :type table_name: str
        :param old_column_name: The current name of the column.
        :type old_column_name: str
        :param new_column_name: The new name for the column.
        :type new_column_name: str
        """
        # check if any index is referring to the column
        sql_code = f"SELECT indexname, indexdef FROM pg_indexes WHERE indexdef LIKE '%%(%%{old_column_name}%%)%%' and tablename = '{table_name}'"
        index_refering_column = dict(self._execute(sql_code).fetchall())

        # drop indexes referring to the column
        for index_name in index_refering_column:
            self._execute(f"DROP INDEX IF EXISTS {index_name}")

        # rename the column
        self._execute(f"ALTER TABLE {table_name} RENAME COLUMN {old_column_name} TO {new_column_name}")

        # recreate the indexes
        for index_name, index_def in index_refering_column.items():
            new_index_name = index_name.replace(old_column_name, new_column_name)
            new_index_def = re.sub(rf"\(([^)]*?){old_column_name}([^)]*?)\)", rf"(\1{new_column_name}\2)", index_def)
            new_index_def = new_index_def.replace(index_name, new_index_name)
            self._execute(new_index_def)

    def read_range_data(
        self,
        table_name: str,
        query_fields="*",
        start_time: pd.Timestamp = None,
        end_time: pd.Timestamp = None,
        time_column: str = "timestamp",
        filter_fields=None,
    ):
        """
        Read data from a table within a time range.

        :param table_name:
        :type str
        :param query_fields:
        :type QUERYFIELD_TYPE
        :param start_time:
        :type pd.Timestamp
        :param end_time:
        :type pd.Timestamp
        :param time_column:
        :type str
        :param filter_fields:
        :type FILTERFIELD_TYPE
        :return:
        """
        meta = MetaData()
        table = Table(table_name, meta, autoload_with=self.engine)

        if query_fields != "*":
            query_fields = [table.columns[field] for field in query_fields]
        else:
            query_fields = table

        if not filter_fields:
            filter_fields = {}

        def stmt_builder(stmt):
            time_conditions = []
            if start_time:
                time_conditions.append(getattr(table.c, time_column, table.c.end_time) >= start_time)
            if end_time:
                time_conditions.append(getattr(table.c, time_column, table.c.start_time) <= end_time)
            if time_conditions:
                stmt = stmt.where(and_(*time_conditions))
            return stmt

        return self._read_data_batched(table, query_fields, filter_fields, stmt_builder)

    def read_data(self, table_name: str, query_fields: QUERYFIELD_TYPE = "*", filter_fields=None, unique=False):
        """
        Reads data from a table.

        :param table_name: The name of the table to read data from.
        :type table_name: str
        :param query_fields: The fields to query. By default, it queries all fields. Defaults to "*".
        :type query_fields: QUERYFIELD_TYPE, optional
        :param filter_fields: Additional fields to filter by. The keys are the field names and the values are the filter values. Defaults to None.
        :type filter_fields: dict, optional
        :return: A DataFrame containing the queried data.
        :rtype: pd.DataFrame
        """
        meta = MetaData()
        table = Table(table_name, meta, autoload_with=self.engine)

        if query_fields != "*":
            query_fields = [table.columns[field] for field in query_fields]
        else:
            query_fields = table

        def stmt_builder(stmt):
            if unique:
                stmt = stmt.distinct()
            return stmt

        return self._read_data_batched(table, query_fields, filter_fields, stmt_builder)

    def _read_data_batched(self, table, query_fields, filter_fields, stmt_builder):
        """
        Execute a read query with automatic batching of large IN-clause values.

        :param table: SQLAlchemy Table object
        :param query_fields: list of Column objects (already resolved) or Table (for '*')
        :param filter_fields: dict of field_name -> values for filtering
        :param stmt_builder: callable (base_stmt) -> stmt. Applies additional
            clauses (DISTINCT, time range, etc.) on top of the filter conditions.
        :return: pd.DataFrame
        """

        def _make_stmt(conditions=None):
            if isinstance(query_fields, Table):
                stmt = select(query_fields)
            else:
                stmt = select(*query_fields)
            if conditions:
                stmt = stmt.where(and_(*conditions))
            return stmt_builder(stmt)

        if not filter_fields:
            stmt = _make_stmt()
            res = self._execute(stmt)
            return pd.DataFrame(res.fetchall(), columns=res.keys())

        # Split IN-list values into batches so each batch stays under _MAX_SQL_PARAMS
        # total parameters (accounting for all IN clauses simultaneously).
        in_fields = {}
        scalar_fields = {}
        for field, values in filter_fields.items():
            if isinstance(values, Container) and not isinstance(values, str | bytes):
                in_fields[field] = values
            else:
                scalar_fields[field] = values

        if not in_fields:
            # No IN lists at all — single query
            conditions = self._build_conditions(table, scalar_fields)
            stmt = _make_stmt(conditions)
            res = self._execute(stmt)
            return pd.DataFrame(res.fetchall(), columns=res.keys())

        per_field_limit = self._compute_in_field_batch_limit(in_fields)

        # Build batches: slice all IN-lists concurrently until all are consumed
        field_values = {field: list(values) for field, values in in_fields.items()}
        field_lengths = {field: len(vals) for field, vals in field_values.items()}
        max_field_len = max(field_lengths.values())

        frames = []
        offset = 0
        while offset < max_field_len:
            chunk_filter_fields = dict(scalar_fields)
            for field, vals in field_values.items():
                chunk_filter_fields[field] = vals[offset : offset + per_field_limit]
            conditions = self._build_conditions(table, chunk_filter_fields)
            stmt = _make_stmt(conditions)
            res = self._execute(stmt)
            frames.append(pd.DataFrame(res.fetchall(), columns=res.keys()))
            offset += per_field_limit

        return pd.concat(frames, ignore_index=True)

    @staticmethod
    def _build_filtered_table_source(table, filter_fields):
        if not filter_fields:
            return table
        stmt = select(table)
        conditions = SqlManager._build_conditions(table, filter_fields)
        if conditions:
            stmt = stmt.where(and_(*conditions))
        return stmt.subquery(table.name)

    @staticmethod
    def _build_query_fields_rel_across_tables(table_sources, query_fields):
        if query_fields == "*":
            return [text("*")]

        query_fields_rel = []
        for table_name, colnames in query_fields.items():
            if isinstance(colnames, str):
                query_fields_rel.append(table_sources[table_name].c[colnames])
            else:
                query_fields_rel.extend([table_sources[table_name].c[colname] for colname in colnames])
        return query_fields_rel

    def _read_data_across_tables_once(
        self,
        tables,
        joined_columns,
        query_fields,
        filter_fields,
        unique=False,
        join_type: str = "full",
    ):
        if join_type not in {"full", "left", "inner"}:
            raise ValueError(f"Unsupported join_type: {join_type}")
        table_sources = {
            table_name: self._build_filtered_table_source(table, (filter_fields or {}).get(table_name))
            for table_name, table in tables.items()
        }
        table_source_values = list(table_sources.values())
        if not table_source_values:
            return pd.DataFrame()
        left_source = table_source_values[0]

        joined_table = reduce(
            lambda x, y: x.join(
                y,
                and_(*[x.c[col] == y.c[col] for col in joined_columns]),
                full=(join_type == "full"),
                isouter=(join_type == "left"),
            ),
            table_source_values[1:],
            left_source,
        )

        stmt = select(*self._build_query_fields_rel_across_tables(table_sources, query_fields))
        if unique:
            stmt = stmt.distinct()
        stmt = stmt.select_from(joined_table)
        res = self._execute(stmt)
        return pd.DataFrame(res.fetchall(), columns=res.keys())

    def _read_data_across_tables_batched(
        self, tables, joined_columns, query_fields, filter_fields, unique=False, join_type: str = "full"
    ):
        """Execute a cross-table read query with automatic batching of large IN-clause values."""
        if not filter_fields:
            return self._read_data_across_tables_once(
                tables,
                joined_columns=joined_columns,
                query_fields=query_fields,
                filter_fields=None,
                unique=unique,
                join_type=join_type,
            )

        # Build flat index of all IN-list fields across all tables
        # Each entry: (table_name, field, values)
        in_entries = {}  # key: (table_name, field) -> values
        scalar_entries = {}  # key: (table_name, field) -> value
        for table_name, field_dict in filter_fields.items():
            for field, values in field_dict.items():
                if isinstance(values, Container) and not isinstance(values, str | bytes):
                    in_entries[(table_name, field)] = list(values)
                else:
                    scalar_entries[(table_name, field)] = values

        if not in_entries:
            return self._read_data_across_tables_once(
                tables,
                joined_columns=joined_columns,
                query_fields=query_fields,
                filter_fields=filter_fields,
                unique=unique,
                join_type=join_type,
            )

        grouped_in_entries = {}
        for (_table_name, field), values in in_entries.items():
            grouped_in_entries[f"{_table_name}.{field}"] = values
        per_field_limit = self._compute_in_field_batch_limit(grouped_in_entries)

        max_field_len = max(len(vals) for vals in in_entries.values())

        frames = []
        offset = 0
        while offset < max_field_len:
            chunk_filter_fields = {}
            for (tbl, fld), val in scalar_entries.items():
                chunk_filter_fields.setdefault(tbl, {})[fld] = val
            for (tbl, fld), vals in in_entries.items():
                chunk_filter_fields.setdefault(tbl, {})[fld] = vals[offset : offset + per_field_limit]
            frames.append(
                self._read_data_across_tables_once(
                    tables,
                    joined_columns=joined_columns,
                    query_fields=query_fields,
                    filter_fields=chunk_filter_fields,
                    unique=unique,
                    join_type=join_type,
                )
            )
            offset += per_field_limit

        return pd.concat(frames, ignore_index=True)

    def read_data_across_tables(
        self,
        table_names: Sequence[str],
        joined_columns: Sequence[str],
        query_fields: QUERYFIELD_TYPE = "*",
        filter_fields: FILTERFIELD_TYPE = None,
        unique=False,
        join_type: str = "full",
    ):
        """
        Reads data from multiple tables.

        :param table_names: The names of the tables to read data from.
        :type table_names: Sequence[str]
        :param joined_columns: The columns to join the tables on.
        :type joined_columns: Sequence[str]
        :param query_fields: The fields to query. By default, it queries all fields. Defaults to "*".
        :type query_fields: QUERYFIELD_TYPE, optional
        :param filter_fields: Additional fields to filter by. The keys are the field names and the values are the filter values. Defaults to None.
        :type filter_fields: FILTERFIELD_TYPE, optional
        :return: A DataFrame containing the queried data.
        :rtype: pd.DataFrame
        """
        meta = MetaData()
        tables = {table_name: Table(table_name, meta, autoload_with=self.engine) for table_name in table_names}

        return self._read_data_across_tables_batched(
            tables,
            joined_columns=joined_columns,
            query_fields=query_fields,
            filter_fields=filter_fields,
            unique=unique,
            join_type=join_type,
        )

    def _read_extremum_in_group(
        self,
        table_name: str,
        target_column: str | list[str],
        group_column: str | list[str],
        extremum_column: str,
        method: str | Callable,
        filter_fields=None,
    ):
        if isinstance(target_column, str):
            target_column = [target_column]
        if isinstance(group_column, str):
            group_column = [group_column]
        target_column_c = [Column(col) for col in target_column]
        group_column_c = [Column(col) for col in group_column]
        extremum_column_c = Column(extremum_column)

        table_meta = MetaData()

        full_table = (
            Table(table_name, table_meta, *target_column_c, *group_column_c)
            if extremum_column in target_column
            else Table(table_name, table_meta, *target_column_c, *group_column_c, extremum_column_c)
        )

        if isinstance(method, str):
            method = getattr(func, method)

        if filter_fields:
            conditions = [
                (
                    full_table.columns[field].in_(filter_values)
                    if isinstance(filter_values, Container) and not isinstance(filter_values, str | bytes)
                    else full_table.columns[field] == filter_values
                )
                for field, filter_values in filter_fields.items()
            ]
            subquery = (
                self._session.query(*group_column_c, method(extremum_column_c).label("ColExtremum"))
                .where(and_(*conditions))
                .group_by(*group_column_c)
                .subquery()
            )
        else:
            subquery = (
                self._session.query(*group_column_c, method(extremum_column_c).label("ColExtremum"))
                .group_by(*group_column_c)
                .subquery()
            )

        t_full = aliased(full_table)
        t_sub = aliased(subquery)

        cols_res = [getattr(t_full.c, col) for col in group_column + target_column]

        query = self._session.query(*cols_res).join(
            t_sub,
            and_(
                getattr(t_full.c, extremum_column) == t_sub.c.ColExtremum,
                *[getattr(t_full.c, col) == getattr(t_sub.c, col) for col in group_column],
            ),
        )

        return pd.DataFrame(query.all(), columns=group_column + target_column)

    def read_max_in_group(
        self,
        table_name: str,
        target_column: str | list[str],
        group_column: str | list[str],
        extremum_column: str,
        filter_fields=None,
    ):
        return self._read_extremum_in_group(
            table_name, target_column, group_column, extremum_column, "max", filter_fields
        )

    def read_min_in_group(
        self,
        table_name: str,
        target_column: str | list[str],
        group_column: str | list[str],
        extremum_column: str,
        filter_fields=None,
    ):
        return self._read_extremum_in_group(
            table_name, target_column, group_column, extremum_column, "min", filter_fields
        )
