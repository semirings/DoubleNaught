"""Tests for the Load Model cache routes. Network-free: the Hugging Face layer is faked."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from double_touch import model_cache as mc


class FakeHub:
    def __init__(self, root):
        self.root = root
        self.cached = {}  # (repo, rev) -> path
        self.downloads = []
        self.deleted = []

    def cached_path(self, repo, rev):
        return self.cached.get((repo, rev))

    def size_bytes(self, repo, rev):
        if repo == "no/such":
            raise RuntimeError("404")
        return 1234

    def download(self, repo, rev):
        self.downloads.append((repo, rev))
        d = self.root / "hub" / repo.replace("/", "--")
        d.mkdir(parents=True, exist_ok=True)
        (d / "model.safetensors").write_bytes(b"x" * 100)
        self.cached[(repo, rev)] = str(d)
        return str(d)

    def delete(self, repo, rev):
        self.deleted.append((repo, rev))
        self.cached.pop((repo, rev), None)
        return 100


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = FakeHub(tmp_path)
    monkeypatch.setattr(mc, "hub", fake)
    monkeypatch.setattr(mc, "get_index_path", lambda: tmp_path / "model_cache.json")
    app = FastAPI()
    app.include_router(mc.router)
    return TestClient(app), fake, tmp_path


def test_parse_forms():
    assert mc.parse_source("org/name").key == "org/name@main"
    assert mc.parse_source("org/name@v2").revision == "v2"
    u = mc.parse_source("https://huggingface.co/org/name/tree/abc")
    assert (u.repo, u.revision) == ("org/name", "abc")
    assert mc.parse_source("/tmp/m.gguf").kind == "file"
    for bad in ["", "justaword", "a/b/c", "org/name@..", "http://example.com/x"]:
        with pytest.raises(mc.SourceError):
            mc.parse_source(bad)


def test_miss_without_download_flag_fetches_nothing(env):
    client, fake, _ = env
    r = client.post("/models/resolve", json={"source": "org/name"})
    assert r.status_code == 200
    assert r.json()["status"] == "needs_download"
    assert r.json()["sizeBytes"] == 1234
    assert fake.downloads == []
    assert client.get("/models/cache").json()["entries"] == []


def test_download_then_hit(env):
    client, fake, _ = env
    r = client.post("/models/resolve", json={"source": "org/name", "download": True})
    body = r.json()
    assert body["status"] == "downloaded"
    assert body["format"] == "safetensors"
    assert body["sizeBytes"] == 100
    r2 = client.post("/models/resolve", json={"source": "org/name"})
    assert r2.json()["status"] == "cached"
    assert fake.downloads == [("org/name", "main")]  # only once
    assert [e["key"] for e in client.get("/models/cache").json()["entries"]] == ["org/name@main"]


def test_file_source_is_referenced_not_copied(env):
    client, _, tmp = env
    f = tmp / "m.gguf"
    f.write_bytes(b"gg")
    r = client.post("/models/resolve", json={"source": str(f)})
    assert r.json()["path"] == str(f)
    assert r.json()["format"] == "gguf"
    f.unlink()
    assert client.get("/models/cache").json()["entries"][0]["status"] == "missing"
    assert client.post("/models/resolve", json={"source": str(f)}).status_code == 404


def test_bad_source_and_unknown_repo(env):
    client, _, _ = env
    assert client.post("/models/check", json={"source": "nonsense"}).status_code == 422
    assert client.post("/models/check", json={"source": "no/such"}).status_code == 502


def test_forget_keeps_files_by_default(env):
    client, fake, _ = env
    client.post("/models/resolve", json={"source": "org/name", "download": True})
    r = client.post("/models/forget", json={"source": "org/name"})
    assert r.json()["forgotten"] is True
    assert fake.deleted == []
    assert client.get("/models/cache").json()["entries"] == []
    client.post("/models/resolve", json={"source": "org/name"})
    client.post("/models/resolve", json={"source": "org/name", "download": True})
    r = client.post("/models/forget", json={"source": "org/name", "deleteFiles": True})
    assert fake.deleted == [("org/name", "main")]
    assert r.json()["freedBytes"] == 100


def test_path_is_never_deleted_by_forget(env):
    client, fake, tmp = env
    f = tmp / "keep.gguf"
    f.write_bytes(b"gg")
    client.post("/models/resolve", json={"source": str(f)})
    client.post("/models/forget", json={"source": str(f), "deleteFiles": True})
    assert f.exists() and fake.deleted == []
