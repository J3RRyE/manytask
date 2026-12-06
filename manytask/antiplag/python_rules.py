"""Подготовка Python-правил для вычисления антиплагиата."""

import __future__

import ast
import keyword
import sys
from collections.abc import Callable, Mapping
from types import CodeType, ModuleType
from typing import Any
from uuid import uuid4

from .catalog import FUNCTIONS
from .data_types import make_record


RESERVED = frozenset(FUNCTIONS) | frozenset(
    """
    abs all any bool dict enumerate float int len list max min round set sorted str sum tuple zip
    commit left right value result run
    """.split()
)


def script_name(name: str) -> str:
    if not name.isascii() or not name.isidentifier() or name.startswith("_") or keyword.iskeyword(name):
        raise ValueError("Имя должно быть Python-идентификатором без начального подчёркивания")
    if name in RESERVED:
        raise ValueError("Имя уже используется встроенной функцией или переменной")
    return name


def compile_script(source: str) -> CodeType:
    """Проверить синтаксис модуля и наличие точки входа без выполнения кода."""
    if len(source) > 16_000:
        raise ValueError("Слишком длинный скрипт")
    filename = "<antiplag script>"
    tree = ast.parse(source, filename=filename, mode="exec")
    entries = [
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run"
    ]
    if len(entries) != 1 or not isinstance(entries[0], ast.FunctionDef):
        raise ValueError("Определите ровно одну функцию def run(...) на уровне модуля")
    return compile(tree, filename, "exec", flags=__future__.annotations.compiler_flag, dont_inherit=True)


def compile_expression(source: str) -> CodeType:
    if len(source) > 2_000:
        raise ValueError("Слишком длинная формула")
    return compile(source.strip(), "<antiplag condition>", "eval", dont_inherit=True)


def strict_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("Условие и фильтр должны возвращать True или False")
    return value


class _RegisteredScript:
    def __init__(self, name: str, load: Callable[[], Callable[..., Any]]):
        self._name = name
        self._load = load
        self._handler: Callable[..., Any] | None = None
        self._loading = False

    def resolve(self) -> Callable[..., Any]:
        if self._loading:
            raise ValueError(f"Циклическая зависимость при загрузке скрипта «{self._name}»")
        if self._handler is None:
            self._loading = True
            try:
                self._handler = self._load()
            finally:
                self._loading = False
        return self._handler

    @property
    def __wrapped__(self) -> Callable[..., Any]:
        return self.resolve()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.resolve(), name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.resolve()(*args, **kwargs)


class PythonRules:
    """Общий набор имён для правил, выполняемых внутри одного запуска."""

    def __init__(
        self,
        functions: Mapping[str, str],
        *,
        overrides: Mapping[str, Callable[..., Any]] | None = None,
        types: Mapping[str, str] | None = None,
    ):
        records = {script_name(name): make_record(name, schema) for name, schema in (types or {}).items()}
        self.namespace: dict[str, Callable[..., Any]] = {**FUNCTIONS, **(overrides or {}), **records}
        self._modules: list[ModuleType] = []
        for name, source in functions.items():
            self.register(name, source)

    def register(self, name: str, source: str) -> Callable[..., Any]:
        name = script_name(name)
        if name in self.namespace:
            raise ValueError(f"Имя «{name}» уже занято")
        handler = _RegisteredScript(name, lambda: self.function(source))
        self.namespace[name] = handler
        for module in self._modules:
            module.__dict__.setdefault(name, handler)
        return handler

    def resolve(self, name: str) -> Callable[..., Any]:
        handler = self.namespace[name]
        if isinstance(handler, _RegisteredScript):
            return handler.resolve()
        return handler

    def function(self, source: str) -> Callable[..., Any]:
        code = compile_script(source)
        module = ModuleType(f"_antiplag_{uuid4().hex}")
        namespace = module.__dict__
        namespace.update(self.namespace)
        sys.modules[module.__name__] = module
        try:
            exec(code, namespace)
            handler = namespace.get("run")
            if isinstance(handler, _RegisteredScript):
                handler = handler.resolve()
            if not callable(handler):
                raise ValueError("Точка входа run должна быть вызываемой")
        except BaseException:
            sys.modules.pop(module.__name__, None)
            raise
        self._modules.append(module)
        return handler

    def predicate(self, source: str) -> Callable[..., bool]:
        code = compile_expression(source)

        def evaluate(**fields: object) -> bool:
            return strict_bool(eval(code, {**self.namespace, **fields}))

        return evaluate
