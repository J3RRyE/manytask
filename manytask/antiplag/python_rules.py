"""Компиляция ограниченных Python-формул и функций антиплагиата."""

import __future__

import ast
import builtins
import keyword
from collections.abc import Callable, Mapping
from typing import Any

from .catalog import FUNCTIONS


SAFE_BUILTINS = {
    name: getattr(builtins, name)
    for name in (
        "abs",
        "all",
        "any",
        "bool",
        "dict",
        "enumerate",
        "float",
        "int",
        "len",
        "list",
        "max",
        "min",
        "round",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
        "zip",
    )
}
SAFE_ATTRIBUTES = frozenset(
    """
    sha repository student task branches committed_at url files added_lines jobs parents metadata
    path number text id name status ref word line occurrences matches value changed_lines deleted_lines
    elapsed_minutes left_percent right_percent max_percent matched_lines reported
    get items keys values count startswith endswith lower upper casefold strip split replace join
    year month day hour minute second total_seconds
""".split()
)
SAFE_NODES = (
    ast.Expression,
    ast.Module,
    ast.FunctionDef,
    ast.arguments,
    ast.arg,
    ast.Return,
    ast.Assign,
    ast.If,
    ast.Name,
    ast.Load,
    ast.Store,
    ast.Constant,
    ast.Attribute,
    ast.Subscript,
    ast.Slice,
    ast.BoolOp,
    ast.BinOp,
    ast.UnaryOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.keyword,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Set,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.comprehension,
    ast.And,
    ast.Or,
    ast.Not,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.USub,
    ast.UAdd,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
)
RESERVED = frozenset(FUNCTIONS) | SAFE_BUILTINS.keys() | {"commit", "left", "right", "value", "result", "run"}


def script_name(name: str) -> str:
    if not name.isascii() or not name.isidentifier() or name.startswith("_") or keyword.iskeyword(name):
        raise ValueError("Имя должно быть Python-идентификатором без начального подчёркивания")
    if name in RESERVED:
        raise ValueError("Имя уже используется встроенной функцией или переменной")
    return name


def validate_tree(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, SAFE_NODES):
            raise ValueError(f"Конструкция Python недоступна: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr not in SAFE_ATTRIBUTES:
            raise ValueError(f"Поле или метод недоступны: {node.attr}")
        if isinstance(node, (ast.Name, ast.arg)):
            name = node.id if isinstance(node, ast.Name) else node.arg
            if name.startswith("_"):
                raise ValueError("Имена с начальным подчёркиванием недоступны")
        if isinstance(node, ast.Assign) and not all(isinstance(target, ast.Name) for target in node.targets):
            raise ValueError("Присваивать можно только локальным переменным")
        if isinstance(node, ast.Dict) and None in node.keys:
            raise ValueError("Распаковка словарей недоступна")


def script_tree(source: str) -> ast.Module:
    if len(source) > 16_000:
        raise ValueError("Слишком длинная функция")
    tree = ast.parse(source, mode="exec")
    if len(tree.body) != 1 or not isinstance(function := tree.body[0], ast.FunctionDef) or function.name != "run":
        raise ValueError("Определите ровно одну функцию def run(...)")
    if function.end_lineno is None or function.end_lineno - function.lineno >= 50:
        raise ValueError("Функция должна занимать не больше 50 строк")
    if function.decorator_list or sum(isinstance(node, ast.FunctionDef) for node in ast.walk(tree)) > 1:
        raise ValueError("Декораторы и вложенные функции недоступны")
    defaults = [*function.args.defaults, *(node for node in function.args.kw_defaults if node is not None)]
    for default in defaults:
        ast.literal_eval(default)
    validate_tree(tree)
    return tree


def expression_tree(source: str) -> ast.Expression:
    if len(source) > 2_000:
        raise ValueError("Слишком длинная формула")
    tree = ast.parse(source.strip(), mode="eval")
    validate_tree(tree)
    return tree


def strict_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("Условие и фильтр должны возвращать True или False")
    return value


class PythonRules:
    def __init__(
        self,
        functions: Mapping[str, str],
        *,
        overrides: Mapping[str, Callable[..., Any]] | None = None,
    ):
        self.namespace = {"__builtins__": SAFE_BUILTINS, **FUNCTIONS, **(overrides or {})}
        for name, source in functions.items():
            self.namespace[script_name(name)] = self.function(source)

    def function(self, source: str) -> Callable[..., Any]:
        tree = script_tree(source)
        local: dict[str, Any] = {}
        code = compile(tree, "<antiplag function>", "exec", flags=__future__.annotations.compiler_flag)
        exec(code, self.namespace, local)
        return local["run"]

    def predicate(self, source: str) -> Callable[..., bool]:
        code = compile(expression_tree(source), "<antiplag condition>", "eval")

        def evaluate(**fields: object) -> bool:
            return strict_bool(eval(code, {**self.namespace, **fields}))

        return evaluate
