from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum

import pandas as pd


class _UpperStrEnum(str, Enum):  # noqa: UP042
    def __post_init__(self) -> None:
        return None


class YieldUnit(str, Enum):  # noqa: UP042
    DECIMAL = "DECIMAL"
    PERCENT = "PERCENT"


class CurveType(str, Enum):  # noqa: UP042
    PAR = "PAR"
    ZERO = "ZERO"
    FORWARD = "FORWARD"
    DISCOUNT_FACTOR = "DISCOUNT_FACTOR"
    SPREAD = "SPREAD"
    OIS = "OIS"


class IssuerType(str, Enum):  # noqa: UP042
    SOVEREIGN = "SOVEREIGN"
    CORPORATE = "CORPORATE"
    CENTRAL_BANK = "CENTRAL_BANK"
    MUNICIPAL = "MUNICIPAL"
    SUPRANATIONAL = "SUPRANATIONAL"
    AGENCY = "AGENCY"


class ObservationQuality(str, Enum):  # noqa: UP042
    ACTUAL = "ACTUAL"
    ESTIMATED = "ESTIMATED"
    INTERPOLATED = "INTERPOLATED"


def _enum_value(enum_type: type[_UpperStrEnum], value: str | _UpperStrEnum) -> _UpperStrEnum:
    if isinstance(value, enum_type):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{enum_type.__name__} must be a string or enum value")
    normalized = value.strip().upper()
    try:
        return enum_type(normalized)
    except ValueError as exc:
        raise ValueError(f"invalid {enum_type.__name__}: {value}") from exc


@dataclass(frozen=True)
class YieldCurveDefinition:
    code: str
    name: str
    country_code: str
    issuer_type: IssuerType
    currency: str
    curve_type: CurveType
    source: str
    timezone: str
    credit_rating: str | None = None
    compounding: str | None = None
    day_count: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    is_active: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", str(self.code).strip().upper())
        object.__setattr__(self, "name", str(self.name).strip())
        object.__setattr__(self, "country_code", str(self.country_code).strip().upper())
        object.__setattr__(self, "currency", str(self.currency).strip().upper())
        object.__setattr__(self, "source", str(self.source).strip())
        object.__setattr__(self, "timezone", str(self.timezone).strip())
        object.__setattr__(self, "issuer_type", _enum_value(IssuerType, self.issuer_type))
        object.__setattr__(self, "curve_type", _enum_value(CurveType, self.curve_type))

        if len(self.country_code) != 2:
            raise ValueError("country_code must be exactly 2 characters")
        if len(self.currency) != 3:
            raise ValueError("currency must be exactly 3 characters")
        if not self.code:
            raise ValueError("code is required")
        if not self.name:
            raise ValueError("name is required")
        if not self.source:
            raise ValueError("source is required")
        if not self.timezone:
            raise ValueError("timezone is required")


@dataclass(frozen=True)
class YieldCurveNode:
    node_order: int
    tenor_code: str
    tenor_days: int | None = None
    tenor_months: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenor_code", str(self.tenor_code).strip().upper())
        if not self.tenor_code:
            raise ValueError("tenor_code is required")
        if self.node_order < 0:
            raise ValueError("node_order must be non-negative")


def normalize_local_naive(value):
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.tz_localize(None) if value.tz is not None else value
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return value


def normalize_yield_values(values, unit: YieldUnit) -> pd.Series:
    series = values.copy() if isinstance(values, pd.Series) else pd.Series(values)
    numeric = pd.to_numeric(series, errors="coerce")
    if numeric.isna().any():
        raise ValueError("yield values must not be null")

    if not isinstance(unit, YieldUnit):
        try:
            unit = YieldUnit(str(unit).strip().upper())
        except (ValueError, AttributeError) as exc:
            raise ValueError("invalid YieldUnit") from exc

    if unit == YieldUnit.PERCENT:
        normalized = numeric / 100
    else:
        normalized = numeric.copy()

    if (normalized.abs() > 1).any():
        raise ValueError("yield values must be decimal values with absolute value at most 1")
    return normalized


def validate_curve_point_frame(df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(df, pd.DataFrame):
        raise ValueError("curve point frame must be a pandas DataFrame")
    required = ("observed_at", "tenor_code", "yield_value")
    missing = [column for column in required if column not in df.columns]
    if missing:
        raise ValueError(f"missing canonical columns: {', '.join(missing)}")
    if df.loc[:, list(required)].isna().any().any():
        raise ValueError("observed_at, tenor_code, and yield_value key/value cells must not be null")
    return df.copy()
