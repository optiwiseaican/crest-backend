"""Store the recovery secret in crest-backend/.env, so "Forgot password?" works.

It must be the secret the Support recovery panel uses. Either type it:

    .venv/bin/python tools/set_recovery_secret.py

or, on the computer that has the panel, take it from the panel's settings file:

    .venv/bin/python tools/set_recovery_secret.py --from-panel ../support-recovery-panel/.env.local

The secret is never printed. Restart the backend afterwards. Anyone who has the secret can
reset administrator passwords, so keep .env private.
"""
import argparse
import getpass
import hashlib
import os
import sys
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
KEY = "RECOVERY_SHARED_SECRET"
MIN_LENGTH = 32


def panel_secret(text: str) -> str:
    """The panel's secret: set explicitly, or derived from its session secret."""
    values = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            values[key.strip()] = value.strip()
    if values.get(KEY):
        return values[KEY]
    session = values.get("SESSION_SECRET", "")
    if len(session) < MIN_LENGTH:
        raise ValueError("The panel file has no usable RECOVERY_SHARED_SECRET or SESSION_SECRET.")
    return hashlib.sha256(f"CRESCENT_ADMIN_RECOVERY_V2|{session}".encode()).hexdigest()


def store(secret: str, env_file: Path) -> None:
    """Replace or add the line in .env, readable by its owner only."""
    if len(secret) < MIN_LENGTH or any(c.isspace() or c in "'\"#" for c in secret):
        raise ValueError(f"The secret needs {MIN_LENGTH} or more characters, "
                         "without spaces, quotes or #.")
    lines = env_file.read_text("utf-8").splitlines() if env_file.exists() else []
    lines = [line for line in lines if line.partition("=")[0].strip() != KEY]
    temporary = env_file.with_name(env_file.name + ".tmp")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as out:
        out.write("\n".join([*lines, f"{KEY}={secret}"]) + "\n")
    os.replace(temporary, env_file)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from-panel", type=Path, metavar="FILE",
                        help="settings file of the Support recovery panel")
    args = parser.parse_args()
    try:
        secret = (panel_secret(args.from_panel.read_text("utf-8")) if args.from_panel
                  else getpass.getpass("Recovery secret: ").strip())
        store(secret, ENV_FILE)
    except (OSError, ValueError) as exc:
        print(f"Not saved: {exc}", file=sys.stderr)
        return 1
    print(f"Saved in {ENV_FILE}. Restart the backend to use it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
