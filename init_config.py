"""Generate local settings once without overwriting existing credentials."""

import os
import secrets
import sys
from pathlib import Path

os.umask(0o077)
if sys.argv[1:] == ["--upgrade"]:
    path = Path(".env")
    if not path.is_file() or path.is_symlink():
        raise SystemExit("Expected an existing private .env file.")
    path.chmod(0o600)
    original = path.read_text()
    for name in ("ADMIN_TOKEN", "VAULT_KEY"):
        if any(
            line.strip().removeprefix("export ").split("=")[0].strip() == name
            for line in original.splitlines()
        ):
            raise SystemExit(
                "Admin or vault setting already present. No credentials overwritten."
            )
    with path.open("a") as f:
        f.write(
            "\nADMIN_TOKEN="
            + secrets.token_hex(32)
            + "\nVAULT_KEY="
            + secrets.token_hex(32)
            + "\n"
        )
    raise SystemExit(0)
if sys.argv[1:]:
    raise SystemExit("Usage: python3 init_config.py [--upgrade]")
if Path(".env").exists() or Path("searxng").exists():
    raise SystemExit("Existing .env or searxng directory; refusing to overwrite.")
template = Path("settings.template.yml").read_text()
env = Path(".env.example").read_text()
Path("searxng").mkdir()
with Path("searxng/settings.yml").open("x") as f:
    f.write(template.replace("__GENERATE_LOCALLY__", secrets.token_hex(32)))
with Path(".env").open("x") as f:
    for name in ("MCP_API_KEY", "ADMIN_TOKEN", "VAULT_KEY"):
        env = env.replace(name + "=", name + "=" + secrets.token_hex(32), 1)
    f.write(env)
