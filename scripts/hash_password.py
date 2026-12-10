"""Set up (or change) the login: writes AUTH_USERNAME and AUTH_PASSWORD_HASH to .env.

Usage (from the API folder):

    uv run python scripts/hash_password.py           # asks, then updates .env
    uv run python scripts/hash_password.py --print   # only print the hash line

The password is asked twice without echo and only its argon2 hash is
stored. Restart the API afterwards. Changing the password does not log
out devices that already have a token; it does invalidate open file links.
"""

from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path

from argon2 import PasswordHasher

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def _current(name: str, text: str) -> str | None:
    match = re.search(rf"^{name}=[\"']?([^\"'\n]*)[\"']?\s*$", text, flags=re.M)
    return match.group(1) if match else None


def _set(text: str, name: str, line: str) -> str:
    """Replace ``name=...`` (also a commented-out one) or append ``line``."""
    pattern = re.compile(rf"^#?\s*{name}=.*$", flags=re.M)
    if pattern.search(text):
        return pattern.sub(lambda _: line, text, count=1)
    return text.rstrip("\n") + "\n" + line + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--print", action="store_true", help="print the hash, do not touch .env")
    args = parser.parse_args()

    env_text = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""
    username = None
    if not args.print:
        default = _current("AUTH_USERNAME", env_text) or ""
        prompt = f"Username [{default}]: " if default else "Username: "
        username = input(prompt).strip() or default
        if not username:
            print("A username is required.", file=sys.stderr)
            return 1

    password = getpass.getpass("New password: ")
    if len(password) < 8:
        print("Use at least 8 characters.", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat password: ") != password:
        print("The passwords do not match.", file=sys.stderr)
        return 1
    hash_line = f"AUTH_PASSWORD_HASH='{PasswordHasher().hash(password)}'"

    if args.print:
        print(hash_line)
        return 0

    env_text = _set(env_text, "AUTH_USERNAME", f'AUTH_USERNAME="{username}"')
    env_text = _set(env_text, "AUTH_PASSWORD_HASH", hash_line)
    ENV_FILE.write_text(env_text, encoding="utf-8")
    print(f"Saved login for {username!r} in {ENV_FILE}. Restart the API to use it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
