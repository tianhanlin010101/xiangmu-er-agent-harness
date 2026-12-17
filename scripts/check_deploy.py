"""部署输入 preflight：只检查占位值和文件是否存在，不打印密钥内容。"""

from __future__ import annotations

import argparse
from pathlib import Path

PLACEHOLDER_SITE = "api.example.com"
PLACEHOLDER_EMAIL = "ops@example.com"
PLACEHOLDER_WEBHOOK = "your-webhook.example"
CORE_SECRETS = ("api_key", "llm_api_key", "postgres_dsn", "postgres_password")
OPTIONAL_SECRETS = {
    "mcp": ("dashscope_api_key",),
    "embedding": ("embedding_api_key",),
}


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def check_deploy(
    root: Path,
    *,
    check_mcp: bool = False,
    check_embedding: bool = False,
) -> list[str]:
    errors: list[str] = []
    env_path = root / "deploy" / ".env"
    if not env_path.is_file():
        errors.append("缺少 deploy/.env")
        env: dict[str, str] = {}
    else:
        env = _read_env(env_path)
        site = env.get("SITE_ADDRESS", "")
        email = env.get("ACME_EMAIL", "")
        if not site or site == PLACEHOLDER_SITE:
            errors.append("SITE_ADDRESS 仍是占位值，不能申请证书")
        if not email or email == PLACEHOLDER_EMAIL:
            errors.append("ACME_EMAIL 仍是占位值，不能申请证书")

    alert_path = root / "deploy" / "alertmanager" / "alertmanager.yml"
    if not alert_path.is_file():
        errors.append("缺少 deploy/alertmanager/alertmanager.yml")
    else:
        text = alert_path.read_text(encoding="utf-8")
        if PLACEHOLDER_WEBHOOK in text:
            errors.append("alertmanager.yml 仍含占位 webhook")

    secrets_dir = root / "deploy" / "secrets"
    names = list(CORE_SECRETS)
    if check_mcp:
        names.extend(OPTIONAL_SECRETS["mcp"])
    if check_embedding:
        names.extend(OPTIONAL_SECRETS["embedding"])
    for name in names:
        path = secrets_dir / name
        if not path.is_file():
            errors.append(f"缺少 deploy/secrets/{name}")
            continue
        if path.stat().st_size == 0:
            errors.append(f"deploy/secrets/{name} 为空")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查生产部署输入是否仍是占位值")
    parser.add_argument("--root", default=".")
    parser.add_argument("--check-mcp", action="store_true")
    parser.add_argument("--check-embedding", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    errors = check_deploy(root, check_mcp=args.check_mcp, check_embedding=args.check_embedding)
    if errors:
        print("部署 preflight 失败：")
        for item in errors:
            print(f"- {item}")
        return 1
    print("部署 preflight 通过（未打印任何密钥）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
