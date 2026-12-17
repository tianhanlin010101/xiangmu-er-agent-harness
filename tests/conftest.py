"""默认不跑 integration / e2e，命令行 `-m` 可以覆盖。"""


def pytest_configure(config) -> None:
    expr = (getattr(config.option, "markexpr", None) or "").strip()
    if not expr:
        config.option.markexpr = "not integration and not e2e"
