"""Tests for the confined JSON file store (/store)."""

from __future__ import annotations

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from double_touch.store_router import MAX_BYTES, get_store_root, router


@pytest.fixture
def env(tmp_path):
    """A scratch storage root wired into a minimal app (never the real storage/)."""
    root = tmp_path / "storage"
    root.mkdir()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_store_root] = lambda: root
    return {"client": TestClient(app), "root": root, "tmp": tmp_path}


# --- Round trip ---------------------------------------------------------------


def test_put_then_get_returns_the_same_text(env):
    text = '{"rows": ["a"], "cols": ["b"], "vals": ["c"]}'
    put = env["client"].put("/store/inventory.json", content=text)
    assert put.status_code == 200
    assert put.json() == {"path": "inventory.json", "bytes": len(text)}

    got = env["client"].get("/store/inventory.json")
    assert got.status_code == 200
    assert got.text == text
    assert (env["root"] / "inventory.json").read_text() == text


def test_put_overwrites_and_leaves_no_temp_file(env):
    env["client"].put("/store/a.json", content="one")
    env["client"].put("/store/a.json", content="two")
    assert env["client"].get("/store/a.json").text == "two"
    assert [p.name for p in env["root"].iterdir()] == ["a.json"]


def test_put_creates_nested_directories(env):
    r = env["client"].put("/store/categories/categories.json", content="{}")
    assert r.status_code == 200
    assert (env["root"] / "categories" / "categories.json").is_file()


def test_unicode_survives_the_round_trip(env):
    text = '{"caption": "café — 漫画"}'
    env["client"].put("/store/u.json", content=text.encode("utf-8"))
    assert env["client"].get("/store/u.json").content.decode("utf-8") == text


# --- Missing ------------------------------------------------------------------


def test_get_missing_is_404(env):
    assert env["client"].get("/store/nope.json").status_code == 404


def test_delete_removes_the_file(env):
    env["client"].put("/store/w/x.json", content="{}")
    r = env["client"].delete("/store/w/x.json")
    assert r.status_code == 200 and r.json() == {"deleted": True}
    assert not (env["root"] / "w" / "x.json").exists()


def test_delete_missing_is_404(env):
    assert env["client"].delete("/store/nope.json").status_code == 404


# --- Listing ------------------------------------------------------------------


def test_list_returns_sorted_json_names_in_one_directory(env):
    c = env["client"]
    c.put("/store/workflows/b.json", content="{}")
    c.put("/store/workflows/a.json", content="{}")
    c.put("/store/workflows/deeper/c.json", content="{}")
    (env["root"] / "workflows" / "notes.txt").write_text("x")
    (env["root"] / "workflows" / ".hidden.json").write_text("x")

    r = c.get("/store", params={"prefix": "workflows"})
    assert r.status_code == 200
    # Sorted, .json only, no subdirectory contents, no hidden files.
    assert r.json() == {"prefix": "workflows", "files": ["a.json", "b.json"]}


def test_list_of_a_missing_directory_is_empty_not_an_error(env):
    r = env["client"].get("/store", params={"prefix": "workflows"})
    assert r.status_code == 200 and r.json()["files"] == []


def test_list_of_the_root(env):
    env["client"].put("/store/inventory.json", content="{}")
    assert env["client"].get("/store").json()["files"] == ["inventory.json"]


# --- What it refuses ----------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "..%2Fescape.json",
        "%2e%2e%2fescape.json",
        "a%2F..%2F..%2Fescape.json",
        "%2Fetc%2Fpasswd.json",
        ".hidden.json",
        "dir/.hidden.json",
        "notes.txt",  # not .json
        "script.py",
        ".json",  # no stem
        "a//b.json",  # empty segment
        "sp ace.json",
        "semi;colon.json",
    ],
)
def test_bad_paths_are_rejected_on_every_verb(env, path):
    c = env["client"]
    for verb in (c.put, c.get, c.delete):
        kwargs = {"content": "x"} if verb is c.put else {}
        r = verb(f"/store/{path}", **kwargs)
        # Rejected by the path validator itself, not by routing luck.
        assert r.status_code == 400, (verb, path, r.status_code)
    # And nothing was written anywhere under the scratch area.
    assert not list(env["tmp"].rglob("escape.json"))
    assert not (env["root"] / "notes.txt").exists()


def test_a_listing_prefix_cannot_climb_out(env):
    r = env["client"].get("/store", params={"prefix": ".."})
    assert r.status_code == 400
    r = env["client"].get("/store", params={"prefix": "a/../.."})
    assert r.status_code == 400


def test_a_symlink_cannot_carry_a_write_outside_the_root(env):
    outside = env["tmp"] / "outside"
    outside.mkdir()
    os.symlink(outside, env["root"] / "link")

    r = env["client"].put("/store/link/pwn.json", content="{}")
    assert r.status_code == 400
    assert not (outside / "pwn.json").exists()

    # Reading through it is refused too.
    (outside / "secret.json").write_text("{}")
    assert env["client"].get("/store/link/secret.json").status_code == 400


def test_a_file_symlink_pointing_outside_is_refused(env):
    target = env["tmp"] / "private.json"
    target.write_text('{"secret": 1}')
    os.symlink(target, env["root"] / "leak.json")
    assert env["client"].get("/store/leak.json").status_code == 400


def test_oversized_bodies_are_413(env):
    r = env["client"].put("/store/big.json", content=b"x" * (MAX_BYTES + 1))
    assert r.status_code == 413
    assert not (env["root"] / "big.json").exists()


def test_a_body_at_the_limit_is_accepted(env):
    r = env["client"].put("/store/ok.json", content=b"x" * MAX_BYTES)
    assert r.status_code == 200


def test_non_utf8_bodies_are_400(env):
    r = env["client"].put("/store/bin.json", content=b"\xff\xfe\x00bad")
    assert r.status_code == 400
    assert not (env["root"] / "bin.json").exists()
