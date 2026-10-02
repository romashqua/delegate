"""Strict JSON -> frozen dataclass decoding driven by type hints (str, int, float, bool, X | None,
tuple[X, ...], fixed tuples and nested dataclasses). Anything else raises ValueError."""
from __future__ import annotations

import types
import typing
from dataclasses import MISSING, fields, is_dataclass
from typing import Any, get_args, get_origin, get_type_hints


def decode(cls: type, data: Any) -> Any:
    if not isinstance(data, dict):
        raise ValueError(f"{cls.__name__}: ожидался объект")
    hints = get_type_hints(cls)
    kwargs = {}
    for field in fields(cls):
        if field.name not in data:
            if field.default is MISSING:
                raise ValueError(f"{cls.__name__}: нет поля {field.name}")
            continue
        kwargs[field.name] = _value(hints[field.name], data[field.name], f"{cls.__name__}.{field.name}")
    return cls(**kwargs)


def _union(tp: Any, value: Any, where: str) -> Any:
    options = [arg for arg in get_args(tp) if arg is not type(None)]
    if value is None and len(options) < len(get_args(tp)):
        return None
    if len(options) != 1:
        raise ValueError(f"{where}: неподдерживаемый тип {tp}")
    return _value(options[0], value, where)


def _tuple(tp: Any, value: Any, where: str) -> tuple:
    if not isinstance(value, list):
        raise ValueError(f"{where}: ожидался список")
    args = get_args(tp)
    if len(args) == 2 and args[1] is Ellipsis:
        return tuple(_value(args[0], item, where) for item in value)
    if len(args) != len(value):
        raise ValueError(f"{where}: ожидалось {len(args)} элемента")
    return tuple(_value(arg, item, where) for arg, item in zip(args, value))


def _scalar(tp: Any, value: Any, where: str) -> Any:
    if tp is float and isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if tp is int and isinstance(value, int) and not isinstance(value, bool):
        return value
    if tp in (str, bool) and type(value) is tp:
        return value
    raise ValueError(f"{where}: ожидался {getattr(tp, '__name__', tp)}, получено {type(value).__name__}")


def _value(tp: Any, value: Any, where: str) -> Any:
    origin = get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        return _union(tp, value, where)
    if origin is tuple:
        return _tuple(tp, value, where)
    if is_dataclass(tp):
        return decode(tp, value)
    return _scalar(tp, value, where)
