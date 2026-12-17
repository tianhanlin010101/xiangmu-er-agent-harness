import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_deploy.py"
_SPEC = importlib.util.spec_from_file_location("check_deploy", _PATH)
assert _SPEC and _SPEC.loader
check_deploy_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_deploy_mod)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ok_tree(tmp: Path) -> Path:
    _write(
        tmp / "deploy" / ".env",
        "SITE_ADDRESS=api.prod.example\nACME_EMAIL=ops@prod.example\n",
    )
    _write(
        tmp / "deploy" / "alertmanager" / "alertmanager.yml",
        'receivers:\n  - name: ops\n    webhook_configs:\n      - url: "https://hooks.prod.example/alert"\n',
    )
    for name in ("api_key", "llm_api_key", "postgres_dsn", "postgres_password"):
        _write(tmp / "deploy" / "secrets" / name, "dummy\n")
    return tmp


def test_placeholders_fail(tmp_path: Path) -> None:
    _write(
        tmp_path / "deploy" / ".env",
        "SITE_ADDRESS=api.example.com\nACME_EMAIL=ops@example.com\n",
    )
    _write(
        tmp_path / "deploy" / "alertmanager" / "alertmanager.yml",
        'url: "https://your-webhook.example/alert"\n',
    )
    errors = check_deploy_mod.check_deploy(tmp_path)
    names = " ".join(errors)
    assert "SITE_ADDRESS" in names
    assert "ACME_EMAIL" in names
    assert "webhook" in names
    assert "api_key" in names
    assert "dummy" not in names


def test_missing_secret_fails(tmp_path: Path) -> None:
    root = _ok_tree(tmp_path)
    (root / "deploy" / "secrets" / "postgres_dsn").unlink()
    errors = check_deploy_mod.check_deploy(root)
    assert any("postgres_dsn" in item for item in errors)


def test_placeholder_webhook_fails(tmp_path: Path) -> None:
    root = _ok_tree(tmp_path)
    _write(
        root / "deploy" / "alertmanager" / "alertmanager.yml",
        'url: "https://your-webhook.example/alert"\n',
    )
    errors = check_deploy_mod.check_deploy(root)
    assert any("webhook" in item for item in errors)
    assert "https://your-webhook.example/alert" not in " ".join(errors)


def test_real_inputs_pass(tmp_path: Path) -> None:
    root = _ok_tree(tmp_path)
    assert check_deploy_mod.check_deploy(root) == []


def test_optional_mcp_secret(tmp_path: Path) -> None:
    root = _ok_tree(tmp_path)
    errors = check_deploy_mod.check_deploy(root, check_mcp=True)
    assert any("dashscope_api_key" in item for item in errors)
    _write(root / "deploy" / "secrets" / "dashscope_api_key", "dummy\n")
    assert check_deploy_mod.check_deploy(root, check_mcp=True) == []
