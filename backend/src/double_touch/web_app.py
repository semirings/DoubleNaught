"""Serve the built Flutter web app from the backend itself.

Putting the web build on the same address and port as the API means a browser
(an iPad over a VPN, say) needs only one URL, and its requests go to the page's
own origin, so there is no CORS to configure and no backend address to bake into
the build.

Build it with ``flutter build web`` (see the README), which writes
``frontend/build/web``; this module serves that directory at ``/``. Set
``$DN_WEB_DIR`` to serve a build from somewhere else.

Two things to know:

* **The mount must be registered after every API route.** A mount at ``/`` matches
  every path, so anything registered after it would be shadowed. ``app.py`` calls
  :func:`mount_web` as its very last statement for that reason.
* **The directory is looked up per request, not at startup.** Rebuilding the web
  app, or building it for the first time, takes effect without restarting the
  backend. Until a build exists, ``/`` is an ordinary 404.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from starlette.staticfiles import StaticFiles


def web_dir() -> Path:
    """The directory holding the web build (``$DN_WEB_DIR``, else the repo's build)."""
    override = os.environ.get("DN_WEB_DIR")
    if override:
        return Path(override).expanduser()
    # src/double_touch/web_app.py → <repo>/frontend/build/web
    return Path(__file__).resolve().parents[3] / "frontend" / "build" / "web"


class WebFiles(StaticFiles):
    """Static files that the browser must revalidate on every load.

    Flutter's service worker and bootstrap files are not content-hashed, so a
    browser that caches them keeps showing an old build after a rebuild.
    ``no-cache`` still lets the browser reuse a file, but only after checking with
    the server that it has not changed (a cheap 304).
    """

    async def check_config(self) -> None:
        """Skip Starlette's first-request "directory must exist" check.

        It raises on a missing directory even when ``check_dir=False``; here a
        missing build is just a 404 until the first ``flutter build web``.
        """

    async def get_response(self, path, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


def mount_web(app: FastAPI, directory: Optional[Path] = None) -> None:
    """Serve [directory] (default :func:`web_dir`) at ``/``. Call this last."""
    app.mount(
        "/",
        # check_dir=False: the build may not exist yet, or may be rebuilt later.
        WebFiles(directory=directory or web_dir(), html=True, check_dir=False),
        name="web",
    )
