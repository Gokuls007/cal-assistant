"""Store an API key in .env without showing it on screen.

Usage:  .\\.venv\\Scripts\\python.exe scripts\\set_key.py [ANTHROPIC_API_KEY|OPENAI_API_KEY|CAL_API_KEY]

The key is read with getpass (nothing is echoed) and written into .env,
replacing the existing line for that variable or adding one.
"""

from __future__ import annotations

import getpass
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
ALLOWED = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CAL_API_KEY"}


def main() -> int:
    name = sys.argv[1] if len(sys.argv) > 1 else "ANTHROPIC_API_KEY"
    if name not in ALLOWED:
        print(f"Pick one of: {', '.join(sorted(ALLOWED))}")
        return 2
    key = getpass.getpass(f"Paste {name} (hidden), then press Enter: ").strip().strip('"').strip("'")
    if not key:
        print("Nothing entered; .env unchanged.")
        return 1
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    out, replaced = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == name:
            out.append(f"{name}={key}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{name}={key}")
    ENV.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"Saved {name} to .env (fingerprint {hashlib.sha256(key.encode()).hexdigest()[:8]}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
