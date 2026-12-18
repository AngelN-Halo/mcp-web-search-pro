"""Generate local settings once without overwriting existing credentials."""
from pathlib import Path
import os
import secrets

os.umask(0o077)
if Path('.env').exists() or Path('searxng').exists():
    raise SystemExit('Existing .env or searxng directory; refusing to overwrite.')
template = Path('settings.template.yml').read_text()
env = Path('.env.example').read_text()
Path('searxng').mkdir()
with Path('searxng/settings.yml').open('x') as f:
    f.write(template.replace('__GENERATE_LOCALLY__', secrets.token_hex(32)))
with Path('.env').open('x') as f:
    f.write(env.replace('MCP_API_KEY=', 'MCP_API_KEY=' + secrets.token_hex(32), 1))
