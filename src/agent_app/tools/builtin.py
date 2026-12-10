"""计算器与当前时间。不依赖 LangGraph。"""

import ast
import operator
from datetime import datetime

from langchain_core.tools import BaseTool, tool

_UNSUPPORTED = "错误：表达式不受支持（仅支持数字与 + - * / % **）"
_TOO_LARGE = "错误：数值过大，请改用更小的底数或指数"

# 防止 9**9**9 这类表达式把进程算死：幂运算的两端都设上限。
_MAX_EXPONENT = 64
_MAX_BASE = 10**6


class _TooLarge(Exception):
    """幂运算超出安全范围。"""


def _pow(base, exponent):
    if abs(exponent) > _MAX_EXPONENT or abs(base) > _MAX_BASE:
        raise _TooLarge
    return operator.pow(base, exponent)


_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: _pow,
    ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
}

_UNARY = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _eval_node(node: ast.AST):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        return _BINOPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_eval_node(node.operand))
    raise ValueError(_UNSUPPORTED)


@tool
def calculator(expression: str) -> str:
    """支持四则运算、幂、取余，输入必须是纯算术表达式。"""
    try:
        tree = ast.parse(expression, mode="eval")
        value = _eval_node(tree)
    except ZeroDivisionError:
        return "错误：除数不能为零"
    except _TooLarge:
        return _TOO_LARGE
    except (SyntaxError, ValueError, TypeError, OverflowError, MemoryError):
        return _UNSUPPORTED
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _UNSUPPORTED
    return str(value)


@tool
def now() -> str:
    """用于回答现在几点或今天几号。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


BUILTIN_TOOLS: tuple[BaseTool, ...] = (calculator, now)
