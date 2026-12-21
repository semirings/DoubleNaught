"""Tests for serving the Flutter web build from the backend."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from double_touch.web_app import mount_web, web_dir


def _app(directory) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/echo")
    async def echo() -> dict:
        return {"echo": True}

    # Last, as in app.py.
    mount_web(app, directory)
    return app


@pytest.fixture
def build(tmp_path):
    d = tmp_path / "web"
    d.mkdir()
    (d / "index.html").write_text("<!doctype html><title>DN</title>")
    (d / "main.dart.js").write_text("console.log('dn')")
    (d / "assets").mkdir()
    (d / "assets" / "AssetManifest.json").write_text("{}")
    return d


def test_root_serves_index_html(build):
    r = TestClient(_app(build)).get("/")
    assert r.status_code == 200
    assert "<title>DN</title>" in r.text


def test_other_files_are_served_with_their_paths(build):
    c = TestClient(_app(build))
    assert c.get("/main.dart.js").text == "console.log('dn')"
    assert c.get("/assets/AssetManifest.json").json() == {}


def test_api_routes_registered_before_the_mount_are_not_shadowed(build):
    c = TestClient(_app(build))
    assert c.get("/health").json() == {"status": "ok"}
    assert c.post("/echo").json() == {"echo": True}


def test_unknown_paths_are_404_not_index_html(build):
    # A missing API path must not come back as a 200 HTML page.
    r = TestClient(_app(build)).get("/nonexistent/thing")
    assert r.status_code == 404
    assert "<title>DN</title>" not in r.text


def test_files_are_served_with_no_cache(build):
    c = TestClient(_app(build))
    assert c.get("/").headers["cache-control"] == "no-cache"
    assert c.get("/main.dart.js").headers["cache-control"] == "no-cache"


def test_a_missing_build_is_a_404_not_a_crash(tmp_path):
    c = TestClient(_app(tmp_path / "does-not-exist"))
    assert c.get("/").status_code == 404
    assert c.get("/health").status_code == 200  # the API still works


def test_a_build_made_after_startup_is_picked_up_without_a_restart(tmp_path):
    d = tmp_path / "later"
    c = TestClient(_app(d))
    assert c.get("/").status_code == 404
    d.mkdir()
    (d / "index.html").write_text("<title>built</title>")
    assert "built" in c.get("/").text


@pytest.mark.parametrize(
    "path", ["/..%2fsecret.txt", "/%2e%2e/secret.txt", "/assets/..%2f..%2fsecret.txt"]
)
def test_paths_cannot_climb_out_of_the_build_directory(build, path):
    (build.parent / "secret.txt").write_text("TOP SECRET")
    r = TestClient(_app(build)).get(path)
    assert "TOP SECRET" not in r.text


def test_web_dir_honours_the_environment_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DN_WEB_DIR", str(tmp_path / "elsewhere"))
    assert web_dir() == tmp_path / "elsewhere"


def test_web_dir_defaults_to_the_frontend_build(monkeypatch):
    monkeypatch.delenv("DN_WEB_DIR", raising=False)
    assert web_dir().parts[-3:] == ("frontend", "build", "web")
