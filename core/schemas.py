"""Shared Pydantic v2 Annotated field schemas for Adobe FastMCP servers."""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, Field, StrictBool, StrictFloat, StrictInt

from .bridge import text, validate_local_absolute_path


def _validate_single_text(value: str) -> str:
    return text(value, "value", allow_multiline=False)


def _validate_multiline_text(value: str) -> str:
    return text(value, "value", allow_multiline=True)


def _validate_short_name(value: str) -> str:
    return text(value, "name", max_length=255, allow_multiline=False)


def _validate_absolute_path_text(value: str) -> str:
    return validate_local_absolute_path(value, "path")


def _reject_bool_float(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid finite float.")
    return value


def reject_bool_num(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid number")
    return value


_reject_bool_num = reject_bool_num


NonEmptyText = Annotated[str, Field(min_length=1, max_length=32768), AfterValidator(_validate_single_text)]
MultilineText = Annotated[str, Field(min_length=1, max_length=32768), AfterValidator(_validate_multiline_text)]
ShortName = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_validate_short_name)]
AbsolutePathText = Annotated[str, Field(min_length=1, max_length=32768), AfterValidator(_validate_absolute_path_text)]
PositiveInt32 = Annotated[StrictInt, Field(gt=0, le=2147483647)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0, le=2147483647)]
DimensionInt = Annotated[StrictInt, Field(ge=4, le=30000)]
FiniteFloat = Annotated[float, BeforeValidator(_reject_bool_float), Field(allow_inf_nan=False)]
NumInt = Annotated[StrictInt, BeforeValidator(reject_bool_num)]
NumFloat = Annotated[float, BeforeValidator(reject_bool_num)]
NumIntOrFloat = Annotated[StrictInt | StrictFloat, BeforeValidator(reject_bool_num)]
Vector2Or3 = Annotated[
    list[Annotated[float, BeforeValidator(_reject_bool_float), Field(ge=-1000000, le=1000000, allow_inf_nan=False)]],
    Field(min_length=2, max_length=3),
]

__all__ = [
    "AbsolutePathText",
    "DimensionInt",
    "FiniteFloat",
    "MultilineText",
    "NonEmptyText",
    "NonNegativeInt",
    "NumFloat",
    "NumInt",
    "NumIntOrFloat",
    "PositiveInt32",
    "ShortName",
    "StrictBool",
    "Vector2Or3",
    "reject_bool_num",
]
