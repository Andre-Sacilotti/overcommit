"""Testes da tool artifact_create/artifact_list contra um Artifact Server fake.

Rodar: python3 -m pytest -q tests/test_artifact_tools.py
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from orq.chat_tools import ChatTools


class _State:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.uploads: dict[str, dict] = {}
        self.artifacts: list[dict] = []
        self.projects = [{"id": "prj_default", "name": "Default"}]
        self.last_commit: dict | None = None


def _make_handler(state: _State):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth(self):
            if self.headers.get("Authorization") != "Bearer test-token":
                self._json(401, {"error": {"code": "UNAUTHORIZED", "message": "no"}})
                return False
            return True

        def do_GET(self):
            if not self._auth():
                return
            if self.path == "/api/v1/projects":
                return self._json(200, {"projects": state.projects})
            if self.path.startswith("/api/v1/artifacts"):
                return self._json(200, {"artifacts": [], "nextCursor": None})
            return self._json(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

        def do_POST(self):
            if not self._auth():
                return
            from urllib.parse import urlsplit
            route = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            if route == "/api/v1/projects":
                body = json.loads(raw)
                project = {"id": "prj_" + body["name"].lower().replace(" ", "-"),
                           "name": body["name"]}
                state.projects.append(project)
                return self._json(201, {"project": project})
            if route == "/api/v1/uploads":
                body = json.loads(raw)
                upload_id = "upl_1"
                files = []
                for index, item in enumerate(body["files"]):
                    token = f"tok{index}"
                    state.uploads[token] = {"path": item["path"], "size": item["size"],
                                            "uploadId": upload_id}
                    files.append({
                        "method": "PUT",
                        "path": item["path"],
                        "size": item["size"],
                        "uploadUrl": f"http://127.0.0.1:{self.server.server_port}"
                                     f"/api/v1/uploads/{upload_id}/files/{token}",
                    })
                state.last_upload = body
                return self._json(201, {
                    "commitUrl": f"http://127.0.0.1:{self.server.server_port}"
                                 f"/api/v1/uploads/{upload_id}/commit?projectId=prj_default",
                    "expiresAt": "2026-11-19T09:00:00.000Z",
                    "files": files,
                    "manifestDigest": "0" * 64,
                    "projectId": "prj_default",
                    "uploadId": upload_id,
                })
            if route.startswith("/api/v1/uploads/") and route.endswith("/commit"):
                state.last_commit = json.loads(raw)
                artifact = {
                    "id": "art_test",
                    "name": state.last_commit["target"]["name"],
                    "projectId": "prj_default",
                    "createdAt": "2026-11-19T09:00:00.000Z",
                    "currentVersionId": "ver_test",
                    "tags": state.last_commit["target"].get("tags", []),
                    "accessSetting": state.last_commit["target"]["accessSetting"],
                }
                state.artifacts.append(artifact)
                return self._json(201, {
                    "artifact": artifact,
                    "version": {"id": "ver_test", "number": 1},
                    "links": {
                        "review": "http://127.0.0.1:8788/review?artifact=art_test",
                        "artifact": "http://127.0.0.1:8788/artifacts/art_test",
                        "version": "http://x.localhost:8788/",
                    },
                    "replayed": False,
                })
            return self._json(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

        def do_PUT(self):
            if not self._auth():
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            token = self.path.rsplit("/", 1)[-1]
            info = state.uploads.get(token)
            if not info:
                return self._json(404, {"error": {"code": "NOT_FOUND", "message": token}})
            assert len(body) == info["size"], (len(body), info["size"])
            state.files[info["path"]] = body
            return self._json(200, {"path": info["path"], "status": "verified",
                                    "uploadId": info["uploadId"]})

    return Handler


@pytest.fixture
def fake_server(monkeypatch):
    state = _State()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ARTIFACT_SERVER_URL", f"http://127.0.0.1:{server.server_port}")
    yield state, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _tools(tmp_path, base):
    return ChatTools(tmp_path, state_dir=tmp_path / "state",
                     artifact_server={"url": base, "token": "test-token",
                                      "project_id": "prj_default"})


def test_artifact_create_html(fake_server, tmp_path):
    state, base = fake_server
    tools = _tools(tmp_path, base)
    html = "<!doctype html><h1>ORQ</h1>"
    result = tools.execute("artifact_create", {
        "title": "Demo", "description": "desc", "html": html,
        "tags": ["orq", "test"], "project": "orq-artifacts",
    })
    assert result["ok"], result
    assert result["meta"]["artifact_id"] == "art_test"
    assert result["meta"]["description"] == "desc"
    assert state.files["index.html"] == html.encode()
    assert state.last_upload["entryPath"] == "index.html"
    assert state.last_commit["target"]["tags"] == ["orq", "test"]
    assert result["meta"]["review_url"].endswith("art_test")


def test_artifact_create_files_base64_and_validation(fake_server, tmp_path):
    state, base = fake_server
    tools = _tools(tmp_path, base)
    payload = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    result = tools.execute("artifact_create", {
        "title": "Multi",
        "files": [
            {"path": "app.js", "content": "console.log(1)"},
            {"path": "img/logo.png", "content": payload, "encoding": "base64"},
        ],
        "entry": "app.js",
    })
    assert result["ok"], result
    assert state.last_upload["entryPath"] == "app.js"
    assert state.files["app.js"] == b"console.log(1)"
    assert state.files["img/logo.png"].startswith(b"\x89PNG")

    bad = tools.execute("artifact_create", {"title": "Bad", "html": "x",
                                            "files": [{"path": "../evil", "content": "x"}]})
    assert not bad["ok"]
    assert "path" in bad["summary"]

    huge = tools.execute("artifact_create", {"title": "Huge", "html": "x" * (2 * 1024 * 1024 + 1)})
    assert not huge["ok"]
    assert "grande" in huge["summary"]


def test_artifact_list_requires_and_uses_project(fake_server, tmp_path):
    state, base = fake_server
    tools = _tools(tmp_path, base)
    result = tools.execute("artifact_list", {})
    assert result["ok"], result
    assert "0 artifact" in result["summary"]
