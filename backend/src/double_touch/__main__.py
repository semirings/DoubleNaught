"""Entry point: ``python -m double_touch`` (or the ``double-touch`` script)."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv


def main() -> None:
    # 1. Define paths to local and global env files
    local_env = Path(".env")
    global_env = Path.home() / ".gemini" / ".env"

    # 2. Load global env first, then override with local env if present
    if global_env.exists():
        load_dotenv(dotenv_path=global_env)

    if local_env.exists():
        load_dotenv(dotenv_path=local_env, override=True)

    from double_touch.serve import hosts_from_env, run

    # 8400 keeps DoubleNaught clear of SegForge, which serves its own FastAPI
    # backend on 8401 so the two can run side by side. The frontend default
    # lives in frontend/lib/backend_config.dart; keep the two in step.
    #
    # DOUBLE_TOUCH_HOST may be a comma-separated list (e.g. "127.0.0.1,100.x.y.z"):
    # the Mac app keeps loopback and a VPN address is added alongside it. See serve.py.
    run(
        "double_touch.app:app",
        hosts_from_env(),
        int(os.environ.get("DOUBLE_TOUCH_PORT", "8400")),
        reload=bool(os.environ.get("DOUBLE_TOUCH_RELOAD")),
    )


if __name__ == "__main__":
    main()
