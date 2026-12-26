"""Testes das tools do chat (sem GPU, sem rede externa).

Rodar: python3 -m pytest -q tests/test_chat_tools.py
"""
from __future__ import annotations

import importlib.util
import shutil
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from orq.chat_tools import ChatTools, TOOL_NAMES, ToolError, get_tool_schema, tool_schemas


# --------------------------------------------------------------------------- fixtures
@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "sub").mkdir()
    return root


@pytest.fixture
def tools(ws, tmp_path):
    return ChatTools(ws, state_dir=tmp_path / "state")


def _make_pdf(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, body: bytes, ctype="text/plain; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/html":
            body = (b"<!doctype html><html><head><title>T</title><style>.x{color:red}</style>"
                    b"</head><body><h1>Hello ORQ</h1><script>alert('x')</script>"
                    b"<p>Public text.</p></body></html>")
            return self._send(200, body, "text/html; charset=utf-8")
        if self.path == "/big":
            return self._send(200, b"x" * 8000)
        if self.path == "/redirect-ssrf":
            return self._send(302, b"", headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        if self.path == "/missing":
            return self._send(404, b"not found")
        return self._send(200, b"ok")


@pytest.fixture
def http_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _write_script(root: Path, name="run.py", body=None):
    p = root / name
    p.write_text(body or "#!/usr/bin/env python3\nprint('ok')\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p


# --------------------------------------------------------------------------- schemas
def test_schemas_openai_llamacpp():
    schemas = tool_schemas()
    names = [s["function"]["name"] for s in schemas]
    assert names == list(TOOL_NAMES)
    for s in schemas:
        assert s["type"] == "function"
        fn = s["function"]
        assert isinstance(fn["description"], str) and fn["description"]
        params = fn["parameters"]
        assert params["type"] == "object"
        assert isinstance(params["properties"], dict)
        assert isinstance(params["required"], list)
        assert "approved" not in params["properties"], "o modelo nao pode auto-aprovar"
    names = {s["function"]["name"] for s in schemas}
    assert {"fetch", "read_file", "write_file", "run_script", "pdf_extract",
            "image_inspect"} <= names
    assert get_tool_schema("fetch")["function"]["name"] == "fetch"
    assert get_tool_schema("nope") is None


def test_capabilities_reports_vision_models_and_fallback(tools):
    caps = tools.capabilities()
    assert caps["image"]["tool_uses_vision"] is False
    assert caps["image"]["vision_available"] is True
    for model in ("orchestrator", "planner", "coder", "coder3d"):
        assert model in caps["image"]["vision_models"]
    assert "researcher" not in caps["image"]["vision_models"]
    assert "image_url" in caps["image"]["preferred_input"]
    assert "ocr" in caps["image"]
    assert caps["approval"]["required_for"] == ["write_file", "run_script"]
    assert isinstance(caps["pdf"]["available"], list)


def test_default_workspace_is_not_cwd(tmp_path):
    from orq.chat_tools_api import build_chat_tools
    tools = build_chat_tools({"state_dir": str(tmp_path / "state")})
    assert tools.workspace == (tmp_path / "state" / "chat_workspace").resolve()
    assert tools.upload_root == (tmp_path / "state" / "chat_uploads").resolve()


# --------------------------------------------------------------------------- read_file
def test_read_file_ok_and_binary(tools, ws):
    (ws / "hello.txt").write_text("linha 1\nlinha 2\n")
    r = tools.execute("read_file", {"path": "hello.txt"})
    assert r["ok"] and "linha 2" in r["text"] and r["meta"]["bytes"] > 0

    (ws / "bin.dat").write_bytes(b"\x00\x01\x02" * 100)
    r = tools.execute("read_file", {"path": "bin.dat"})
    assert r["ok"] and r["meta"]["binary"] is True and r["text"] == ""


def test_read_file_caps_and_traversal(tools, ws, tmp_path):
    (ws / "big.txt").write_text("x" * 500)
    r = ChatTools(ws, limits={"read_max_bytes": 10}).execute("read_file", {"path": "big.txt"})
    assert r["ok"] and r["meta"]["truncated"] is True and r["meta"]["bytes_read"] == 10

    (tmp_path / "secret.txt").write_text("segredo")
    for bad in ("../secret.txt", "sub/../../secret.txt", str(tmp_path / "secret.txt")):
        r = tools.execute("read_file", {"path": bad})
        assert not r["ok"] and ("traversal" in r["summary"] or "fora" in r["summary"]
                                or "absoluto" in r["summary"])

    link = ws / "link.txt"
    link.symlink_to(tmp_path / "secret.txt")
    r = tools.execute("read_file", {"path": "link.txt"})
    assert not r["ok"] and "fora do root" in r["summary"]


# --------------------------------------------------------------------------- write_file
def test_write_requires_approval_and_backup(tools, ws):
    r = tools.execute("write_file", {"path": "sub/new.txt", "content": "v1"})
    assert r["approval_required"] is True and not r["ok"]
    assert not (ws / "sub" / "new.txt").exists()
    token = r["meta"]["approval_token"]
    assert r["preview"]["would_overwrite"] is False

    r = tools.execute("write_file", {"path": "sub/new.txt", "content": "v1"},
                      approved=True, approval_token=token)
    assert r["ok"] and (ws / "sub" / "new.txt").read_text() == "v1"

    r = tools.execute("write_file", {"path": "sub/new.txt", "content": "v2"}, approved=True)
    assert r["ok"] and r["meta"]["backup"] and (ws / "sub" / "new.txt").read_text() == "v2"
    backup = Path(r["meta"]["backup"])
    assert backup.exists() and backup.read_text() == "v1"


def test_write_cap_traversal_symlink_and_stale_token(tools, ws, tmp_path):
    r = ChatTools(ws, limits={"write_max_bytes": 10}).execute(
        "write_file", {"path": "x.txt", "content": "x" * 20}, approved=True)
    assert not r["ok"] and "grande" in r["summary"]

    r = tools.execute("write_file", {"path": "../escaped.txt", "content": "x"}, approved=True)
    assert not r["ok"] and not (tmp_path / "escaped.txt").exists()

    outside = tmp_path / "outside.txt"
    outside.write_text("intacto")
    (ws / "link.txt").symlink_to(outside)
    r = tools.execute("write_file", {"path": "link.txt", "content": "hack"}, approved=True)
    assert not r["ok"] and outside.read_text() == "intacto"

    (ws / "huge.txt").write_bytes(b"x" * 100)
    r = ChatTools(ws, limits={"write_backup_max_bytes": 10}).execute(
        "write_file", {"path": "huge.txt", "content": "novo"}, approved=True)
    assert not r["ok"] and "backup" in r["summary"]

    (ws / "stale.txt").write_text("a")
    preview = tools.execute("write_file", {"path": "stale.txt", "content": "b"})
    token = preview["meta"]["approval_token"]
    (ws / "stale.txt").write_text("mudou")
    r = tools.execute("write_file", {"path": "stale.txt", "content": "b"},
                      approved=True, approval_token=token)
    assert not r["ok"] and r["meta"].get("approval_expired") is True
    assert (ws / "stale.txt").read_text() == "mudou"


def test_uploads_are_read_only_for_write_and_run(ws, tmp_path):
    up = tmp_path / "uploads"
    up.mkdir()
    (up / "note.txt").write_text("upload ok")
    tools = ChatTools(ws, state_dir=tmp_path / "state", upload_root=up)
    assert tools.execute("read_file", {"path": "uploads/note.txt"})["ok"]
    r = tools.execute("write_file", {"path": "uploads/note.txt", "content": "x"}, approved=True)
    assert not r["ok"] and "workspace" in r["summary"]
    script = up / "run.py"
    script.write_text("#!/usr/bin/env python3\nprint('no')\n")
    script.chmod(0o755)
    r = tools.execute("run_script", {"path": "uploads/run.py"}, approved=True)
    assert not r["ok"] and "workspace" in r["summary"]


# --------------------------------------------------------------------------- run_script
def test_run_script_approval_env_and_argv(tools, ws, monkeypatch):
    monkeypatch.setenv("STRATA_API_KEY", "top-secret-do-nao-vazar")
    script = _write_script(ws, "run.py", """#!/usr/bin/env python3
import os, sys
print("ARGS", *sys.argv[1:])
print("SECRET", os.environ.get("STRATA_API_KEY", "ausente"))
print("HOME", os.environ.get("HOME"))
""")
    r = tools.execute("run_script", {"path": "run.py", "args": ["a", "b"]})
    assert r["approval_required"] is True and r["preview"]["command"]

    r = tools.execute("run_script", {"path": "run.py", "args": ["a", "b"]}, approved=True)
    assert r["ok"], r
    assert "ARGS a b" in r["text"]
    assert "top-secret" not in r["text"] and "SECRET ausente" in r["text"]
    assert f"HOME {ws}" in r["text"]
    assert "STRATA_API_KEY" not in r["meta"]["env_keys"]

    r = tools.execute("run_script", {"argv": [str(script.relative_to(ws)), "z"]}, approved=True)
    assert r["ok"] and "ARGS z" in r["text"]


def test_run_script_timeout_and_output_cap(tools, ws, tmp_path):
    _write_script(ws, "slow.py", "#!/usr/bin/env python3\nimport time\ntime.sleep(10)\n")
    t0 = time.time()
    r = tools.execute("run_script", {"path": "slow.py", "timeout_s": 0.3}, approved=True)
    assert r["ok"] is False and r["meta"]["timed_out"] is True
    assert time.time() - t0 < 6

    _write_script(ws, "noisy.py", "#!/usr/bin/env python3\nprint('x' * 50000)\n")
    small = ChatTools(ws, state_dir=tmp_path / "st2", limits={
        "run_output_bytes": 1000, "run_text_chars": 5000})
    r = small.execute("run_script", {"path": "noisy.py"}, approved=True)
    assert r["ok"] and r["meta"]["stdout_truncated"] is True
    assert r["meta"]["stdout_bytes"] >= 50000
    assert len(r["text"]) < 6000


def test_run_script_rejects_bad_targets(tools, ws):
    _write_script(ws, "ok.py")
    r = tools.execute("run_script", {"path": "missing.py"}, approved=True)
    assert not r["ok"]
    (ws / "noexec.py").write_text("#!/usr/bin/env python3\n")
    r = tools.execute("run_script", {"path": "noexec.py"}, approved=True)
    assert not r["ok"] and "executavel" in r["summary"]
    (ws / "sudo").write_text("#!/bin/sh\necho nope\n")
    (ws / "sudo").chmod(0o755)
    r = tools.execute("run_script", {"path": "sudo"}, approved=True)
    assert not r["ok"] and "sudo" in r["summary"]
    r = tools.execute("run_script", {"path": "ok.py", "argv": ["ok.py"]}, approved=True)
    assert not r["ok"] and "nao ambos" in r["summary"]


# --------------------------------------------------------------------------- fetch
def test_fetch_blocks_private_by_default_and_allowlist(http_server):
    cfg = ChatTools(Path.cwd())
    r = cfg.execute("fetch", {"url": http_server + "/html"})
    assert not r["ok"] and "SSRF" in r["summary"]
    for blocked in ("http://[::1]:9/", "http://169.254.169.254/latest/meta-data/"):
        r = cfg.execute("fetch", {"url": blocked})
        assert not r["ok"] and "SSRF" in r["summary"]

    port = http_server.rsplit(":", 1)[1]
    allowed = ChatTools(Path.cwd(), allow_private_hosts=[f"127.0.0.1:{port}"])
    r = allowed.execute("fetch", {"url": http_server + "/html"})
    assert r["ok"], r
    assert "Hello ORQ" in r["text"] and "Public text" in r["text"]
    assert "alert" not in r["text"] and "color:red" not in r["text"]
    assert r["meta"]["status"] == 200 and "text/html" in r["meta"]["content_type"]


def test_fetch_redirect_ssrf_cap_and_errors(http_server, tmp_path):
    port = http_server.rsplit(":", 1)[1]
    allowed = ChatTools(Path.cwd(), allow_private_hosts=[f"127.0.0.1:{port}"])
    r = allowed.execute("fetch", {"url": http_server + "/redirect-ssrf"})
    assert not r["ok"] and ("SSRF" in r["summary"] or "bloqueado" in r["summary"])

    small = ChatTools(Path.cwd(), allow_private_hosts=[f"127.0.0.1:{port}"],
                      limits={"fetch_max_bytes": 100, "fetch_max_chars": 1000})
    r = small.execute("fetch", {"url": http_server + "/big"})
    assert r["ok"] and r["meta"]["truncated"] is True and r["meta"]["bytes"] == 100

    r = allowed.execute("fetch", {"url": http_server + "/missing"})
    assert not r["ok"] and r["meta"]["status"] == 404

    for bad in ("ftp://example.com/x", "file:///etc/passwd", "http://user:pass@example.com/x"):
        assert not allowed.execute("fetch", {"url": bad})["ok"]


# --------------------------------------------------------------------------- pdf
def test_pdf_extract_text(tools, ws):
    from orq.chat_tools import _pdf_backends
    if not _pdf_backends():
        pytest.skip("nenhum extrator de PDF disponivel")
    (ws / "doc.pdf").write_bytes(_make_pdf("Hello PDF ORQ"))
    r = tools.execute("pdf_extract", {"path": "doc.pdf"})
    assert r["ok"], r
    assert "Hello PDF ORQ" in r["text"]
    assert r["meta"]["backend"] in _pdf_backends()
    assert r["meta"]["pages_total"] == 1


def test_pdf_invalid_and_cap(tools, ws):
    (ws / "fake.pdf").write_text("nao e pdf")
    r = tools.execute("pdf_extract", {"path": "fake.pdf"})
    assert not r["ok"] and "PDF" in r["summary"]

    (ws / "doc.pdf").write_bytes(_make_pdf("x"))
    small = ChatTools(ws, limits={"pdf_max_bytes": 10})
    r = small.execute("pdf_extract", {"path": "doc.pdf"})
    assert not r["ok"] and "grande" in r["summary"]


def test_pdf_pages_data_uris_for_vision(tools, ws):
    from orq.chat_tools import _load_pymupdf
    if _load_pymupdf() is None and not shutil.which("pdftoppm"):
        pytest.skip("PyMuPDF/pdftoppm ausente")
    (ws / "scan.pdf").write_bytes(_make_pdf("pagina para vision"))
    r = tools.pdf_pages_data_uris("scan.pdf", max_pages=2, dpi=72)
    assert r["ok"], r
    assert len(r["pages"]) == 1
    assert r["pages"][0]["data_uri"].startswith("data:image/png;base64,")
    assert r["meta"]["pages_total"] == 1
    with pytest.raises(ToolError):
        tools.pdf_pages_data_uris("../etc/passwd")


# --------------------------------------------------------------------------- imagem
def _make_image(path: Path, text="HELLO ORQ", exif_text=None):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1000, 400), "white")
    if text:
        font = None
        for name in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if Path(name).exists():
                font = ImageFont.truetype(name, 110)
                break
        if font is None:
            font = ImageFont.load_default()
        ImageDraw.Draw(img).text((40, 100), text, fill="black", font=font)
    kwargs = {}
    if exif_text:
        exif = Image.Exif()
        exif[315] = exif_text           # Artist
        kwargs["exif"] = exif
    img.save(path, **kwargs)
    return path


def test_image_metadata_and_exif(tools, ws):
    try:
        _make_image(ws / "pic.jpg", text="", exif_text="orq-test")
    except ImportError:
        pytest.skip("Pillow ausente")
    r = tools.execute("image_inspect", {"path": "pic.jpg", "ocr": False})
    assert r["ok"], r
    assert r["meta"]["width"] == 1000 and r["meta"]["height"] == 400
    assert r["meta"]["format"] == "JPEG"
    assert r["meta"]["tool_uses_vision"] is False
    assert "coder" in r["meta"]["vision_models"]
    assert r["meta"]["exif"].get("Artist") == "orq-test"


def test_image_data_uri_for_vision_models(tools, ws, tmp_path):
    try:
        _make_image(ws / "vision.png", text="")
        _make_image(ws / "vision.bmp", text="")
    except ImportError:
        pytest.skip("Pillow ausente")
    r = tools.image_data_uri("vision.png")
    assert r["ok"] and r["data_uri"].startswith("data:image/png;base64,")
    assert r["meta"]["vision_models"]
    # formatos fora do trio aceito por APIs de visao sao convertidos para PNG
    r = tools.image_data_uri("vision.bmp")
    assert r["ok"] and r["data_uri"].startswith("data:image/png;base64,")
    assert r["meta"]["converted_to_png"] is True
    outside = _make_image(tmp_path / "outside.png", text="")
    (ws / "vlink.png").symlink_to(outside)
    with pytest.raises(ToolError):
        tools.image_data_uri("vlink.png")


def test_image_ocr_when_tesseract_present(tools, ws):
    if not shutil.which("tesseract"):
        pytest.skip("tesseract ausente")
    try:
        _make_image(ws / "pic.png", text="HELLO ORQ")
    except ImportError:
        pytest.skip("Pillow ausente")
    r = tools.execute("image_inspect", {"path": "pic.png"})
    assert r["ok"] and r["meta"]["ocr"]["available"] is True
    assert r["meta"]["ocr"]["used"] is True
    assert "HELLO" in r["text"].upper()


def test_image_traversal(tools, ws, tmp_path):
    outside = _make_image(tmp_path / "outside.png", text="")
    (ws / "link.png").symlink_to(outside)
    r = tools.execute("image_inspect", {"path": "link.png"})
    assert not r["ok"] and "fora do root" in r["summary"]


# --------------------------------------------------------------------------- API
def test_api_tools_execute_and_approval(tmp_path, ws):
    from fastapi.testclient import TestClient
    from orq.chat_tools_api import build_app

    app = build_app({"state_dir": str(tmp_path / "state"),
                     "chat_tools": {"workspace": str(ws)}})
    client = TestClient(app, base_url="http://127.0.0.1")

    r = client.get("/api/chat/tools")
    assert r.status_code == 200
    data = r.json()
    assert [t["function"]["name"] for t in data["tools"]] == list(TOOL_NAMES)
    assert "coder3d" in data["capabilities"]["image"]["vision_models"]

    (ws / "api.txt").write_text("api ok")
    r = client.post("/api/chat/tools/execute",
                    json={"name": "read_file", "arguments": {"path": "api.txt"}})
    assert r.status_code == 200 and r.json()["ok"] and "api ok" in r.json()["text"]

    r = client.post("/api/chat/tools/execute",
                    json={"name": "write_file", "arguments": {"path": "novo.txt", "content": "x"}})
    assert r.status_code == 200 and r.json()["approval_required"] is True
    assert not (ws / "novo.txt").exists()

    r = client.post("/api/chat/tools/execute",
                    json={"name": "write_file", "arguments": {"path": "novo.txt", "content": "x"},
                          "approved": True})
    assert r.status_code == 200 and r.json()["ok"] and (ws / "novo.txt").exists()

    r = client.post("/api/chat/tools/execute",
                    json={"name": "read_file", "arguments": {"path": "api.txt"}},
                    headers={"Origin": "http://evil.invalid"})
    assert r.status_code == 403


def test_api_upload_and_inspect(tmp_path, ws):
    from fastapi.testclient import TestClient
    from orq.chat_tools_api import build_app

    try:
        _make_image(tmp_path / "upload.png", text="")
        data = (tmp_path / "upload.png").read_bytes()
    except ImportError:
        pytest.skip("Pillow ausente")

    app = build_app({"state_dir": str(tmp_path / "state"),
                     "chat_tools": {"workspace": str(ws)}})
    client = TestClient(app, base_url="http://127.0.0.1")

    r = client.post("/api/chat/uploads?filename=../../evil.png&chat_id=abc",
                    content=data, headers={"Content-Type": "image/png"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "evil.png" and body["ref"].startswith("uploads/abc/")
    assert body["saved_to"].startswith(str(tmp_path / "state" / "chat_uploads" / "abc"))
    assert not (tmp_path / "evil.png").exists()
    assert "coder" in body["vision"]["models"]

    r = client.post("/api/chat/tools/execute",
                    json={"name": "image_inspect",
                          "arguments": {"path": body["ref"], "ocr": False}})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["meta"]["width"] == 1000

    r = client.post("/api/chat/vision/image", json={"path": body["ref"]})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["data_uri"].startswith("data:image/png;base64,")
    r = client.post("/api/chat/vision/image", json={"path": "../../etc/passwd"})
    assert r.status_code == 400

    r = client.post("/api/chat/uploads?filename=doc.pdf&chat_id=abc",
                    content=_make_pdf("pdf para vision"), headers={"Content-Type": "application/pdf"})
    assert r.status_code == 200, r.text
    pdf_ref = r.json()["ref"]
    r = client.post("/api/chat/vision/pdf", json={"path": pdf_ref, "max_pages": 1, "dpi": 72})
    if r.status_code != 200:
        assert r.status_code == 400
    elif r.json()["ok"]:
        assert r.json()["pages"][0]["data_uri"].startswith("data:image/png;base64,")
    else:
        # sem PyMuPDF/pdftoppm o resultado e estruturado, nunca 500
        assert "PyMuPDF" in r.json()["summary"] or "pdftoppm" in r.json()["summary"]

    r = client.post("/api/chat/uploads?filename=nota.txt&chat_id=abc",
                    content=b"hello", headers={"Content-Type": "text/plain"})
    assert r.status_code == 415

    r = client.post("/api/chat/uploads?filename=pic.png&chat_id=abc",
                    content=b"not an image", headers={"Content-Type": "image/png"})
    assert r.status_code == 415

    # multipart tambem funciona quando python-multipart esta instalado
    if importlib.util.find_spec("multipart") is None:
        pytest.skip("python-multipart ausente")
    r = client.post("/api/chat/uploads?chat_id=abc",
                    files={"file": ("multi.png", data, "image/png")})
    assert r.status_code == 200 and r.json()["name"] == "multi.png"
