"""Параметры запуска и их привязка к сигнатуре пресета."""

import ast
from collections.abc import Callable
from inspect import BoundArguments, signature
from typing import Any, Literal

from pydantic import BaseModel, Field

from .catalog import SINGLE


class RunSpec(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    preset: str = Field(min_length=1, max_length=80)
    mode: Literal["single", "within", "between"]
    task: str = Field(default="", max_length=160)
    sources: list[str] = Field(min_length=1)
    args: str = Field(default="", max_length=4000)
    condition: str = Field(default="value > 0", min_length=1, max_length=2000)
    left: str = Field(default="True", min_length=1, max_length=2000)
    right: str = Field(default="True", min_length=1, max_length=2000)
    latest: bool = False


def preset_arguments(source: str) -> tuple[list[object], dict[str, object]]:
    """Разобрать аргументы как Python-литералы без выполнения кода."""
    call = ast.parse(f"preset({source})", mode="eval").body
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "preset":
        raise ValueError("Укажите аргументы в синтаксисе Python")
    named = {}
    for arg in call.keywords:
        if arg.arg is None or arg.arg in named:
            raise ValueError("Укажите каждое имя аргумента один раз, без **")
        named[arg.arg] = ast.literal_eval(arg.value)
    return [ast.literal_eval(arg) for arg in call.args], named


def bound_preset(handler: Callable[..., Any], spec: RunSpec) -> BoundArguments:
    positional, named = preset_arguments(spec.args)
    subjects = (None,) if spec.mode == SINGLE else (None, None)
    try:
        bound = signature(handler).bind(*subjects, *positional, **named)
    except TypeError as error:
        raise ValueError(str(error)) from error
    bound.apply_defaults()
    return bound
