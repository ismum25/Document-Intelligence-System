"""Create or complete .env from .env.example with fresh random secrets (`make env`).

Existing values in .env (for example your GEMINI_API_KEY) are never changed; only settings
that are missing get appended. Placeholders become random URL-safe secrets. Mode is 0600.
Nothing is printed except key names.
"""

import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE, TARGET = ROOT / ".env.example", ROOT / ".env"


def _keys(text: str) -> set[str]:
    return {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }


def main() -> int:
    existing = TARGET.read_text() if TARGET.exists() else ""
    have = _keys(existing)
    added: list[str] = []
    out: list[str] = []
    for line in EXAMPLE.read_text().splitlines():
        key, sep, value = line.partition("=")
        if not sep or line.startswith("#") or key in have:
            continue
        # token_urlsafe is URL-safe, so it can sit inside DATABASE_URL/REDIS_URL unescaped.
        out.append(f"{key}={value.replace('change-me', secrets.token_urlsafe(32))}")
        added.append(key)
    if not added:
        print(".env is complete; nothing to add.")
        return 0
    fd = os.open(TARGET, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as env_file:
        if existing and not existing.endswith("\n"):
            env_file.write("\n")
        env_file.write("\n# --- added by scripts/init_env.py (see .env.example) ---\n")
        env_file.write("\n".join(out) + "\n")
    os.chmod(TARGET, 0o600)
    print("Added to .env:", ", ".join(added))
    if "GEMINI_API_KEY" in added:
        print("Fill in GEMINI_API_KEY / OPENROUTER_API_KEY yourself.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
