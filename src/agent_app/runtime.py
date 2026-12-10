"""请求级作用域。节点在调用工具前写入，工具内读取。"""

from contextvars import ContextVar, Token

from agent_app.deps import Deps, RunContext

_DEPS: ContextVar[Deps | None] = ContextVar("deps", default=None)
_CTX: ContextVar[RunContext | None] = ContextVar("ctx", default=None)


def set_scope(deps: Deps, ctx: RunContext) -> tuple[Token, Token]:
    return _DEPS.set(deps), _CTX.set(ctx)


def reset_scope(tokens: tuple[Token, Token]) -> None:
    _DEPS.reset(tokens[0])
    _CTX.reset(tokens[1])


def current_deps() -> Deps:
    deps = _DEPS.get()
    if deps is None:
        raise RuntimeError("工具必须在图节点内调用")
    return deps


def current_ctx() -> RunContext:
    ctx = _CTX.get()
    if ctx is None:
        raise RuntimeError("缺少 RunContext")
    return ctx
