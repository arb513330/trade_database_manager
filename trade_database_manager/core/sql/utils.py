# @Time    : 2024/10/31 21:07
# @Author  : YQ Tsui
# @File    : utils.py
# @Purpose : utility functions for sqlmanager

from datetime import date, datetime

import numpy as np
import pandas as pd
from sqlalchemy import MetaData, Table
from sqlalchemy.types import DOUBLE_PRECISION, Date, DateTime, Integer, String, Text, TypeEngine


def reflected_column_types(engine, table_name: str, df: pd.DataFrame, schema: str | None = None) -> dict:
    """Return reflected database types for DataFrame columns present in a table.

    Supplying these types to ``DataFrame.to_sql`` prevents pandas from inferring
    an all-null date/datetime column as text when appending to a typed table.
    """
    table = Table(table_name, MetaData(), autoload_with=engine, schema=schema)
    requested_names = [str(name) for name in df.columns]
    requested_names.extend(str(name) for name in df.index.names if name is not None)
    return {
        name: table.c[name].type
        for name in dict.fromkeys(requested_names)
        if name in table.c
    }


def infer_sql_type(input_type):
    if isinstance(input_type, TypeEngine):
        return input_type
    if isinstance(input_type, tuple | list):
        input_type, *args = input_type
    else:
        args = ()
    if issubclass(input_type, str):
        if args:
            return String(*args)
        return Text()
    if issubclass(input_type, int | np.signedinteger):
        return Integer()
    if issubclass(input_type, np.floating | float):
        return DOUBLE_PRECISION()
    if issubclass(input_type, bool | np.bool_):
        return Integer()
    if issubclass(input_type, np.datetime64 | pd.Timestamp | datetime):
        return Date() if args and args[0] else DateTime()
    if issubclass(input_type, date):
        return Date()
    raise ValueError(f"Unsupported type {input_type}")
