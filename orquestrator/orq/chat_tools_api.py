"""Router opcional das tools do chat (stand-alone).

Nao e registrado no `scheduler.py` nesta rodada. Para integrar no merge, depois de
``register_api(app, cfg)`` em ``scheduler.build_app``::

    from orq.chat_tools_api import register_chat_tools_api
    register_chat_tools_api(app, cfg)

Configuracao (nova chave em `config.yaml`, sem tocar na existente)::

    chat_tools:
      workspace: /home/user/strata          # root das tools de arquivo
      allow_private_hosts:                   # SSRF: liberar apenas o necessario
        - "127.0.0.1:8787"
      upload_max_bytes: 20971520
      limits:                                # opcional: sobrescreve DEFAULT_LIMITS
        run_timeout_s: 60

Endpoints:
- ``GET  /api/chat/tools``           schemas OpenAI + capacidades/limites.
- ``POST /api/chat/tools/execute``   {name, arguments, approved, approval_token?}.
- ``POST /api/chat/vision/image``    {path} -> data URI `image_url` (UI; nao e tool).
- ``POST /api/chat/vision/pdf``      {path, max_pages?, dpi?} -> paginas em data URI.
- ``POST /api/chat/uploads``         corpo binario cru (ou multipart campo `file`)
                                     com ``?filename=...&chat_id=...``, salvo em
                                     ``state_dir/chat_uploads/<chat_id>/``.

Todos os POSTs checam Host/Origin via ``local_post_ok`` (loopback apenas).
O campo ``approved`` e de nivel de requisicao, nunca um argumento da tool: um
modelo nao consegue auto-aprovar `write_file`/`run_script`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import local_post_ok
from .chat_tools import ChatTools, TOOL_NAMES, tool_schemas

__all__ = [
    "register_chat_tools_api", "build_app", "build_chat_tools",
    "sanitize_filename", "sniff_upload", "ALLOWED_UPLOAD_EXTS",
]

DEFAULT_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_MAX_BYTES = 64 * 1024 * 1024
MAX_TOOL_JSON_BYTES = 4 * 1024 * 1024
CHAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# Formatos aceitos no upload do chat. O backend de tool correspondente decide o
# que consegue inspecionar (Pillow/tesseract para imagem; pdftotext/pypdf para PDF).
ALLOWED_UPLOAD_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".pdf",
}

_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png", {"image"}),
    (b"\xff\xd8\xff", "jpeg", {"image"}),
    (b"GIF87a", "gif", {"image"}),
    (b"GIF89a", "gif", {"image"}),
    (b"BM", "bmp", {"image"}),
    (b"II*\x00", "tiff", {"image"}),
    (b"MM\x00*", "tiff", {"image"}),
    (b"%PDF-", "pdf", {"pdf"}),
)


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message}}, status_code=status)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _read_json_limited(request: Request, limit: int) -> tuple[dict | None, str | None]:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        return None, f"corpo grande demais (limite {limit} bytes)"
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > limit:
            return None, f"corpo grande demais (limite {limit} bytes)"
        buf += chunk
    try:
        obj = json.loads(bytes(buf))
    except Exception:
        return None, "JSON invalido"
    if not isinstance(obj, dict):
        return None, "corpo deve ser um objeto JSON"
    return obj, None


def sanitize_filename(raw: str, fallback: str = "upload") -> str:
    """Basename ASCII seguro, sem path, sem dotfiles, tamanho limitado."""
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    stem, ext = os.path.splitext(name)
    ext = re.sub(r"[^A-Za-z0-9.]", "", ext.lower())[:12]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    if not stem or stem in (".", ".."):
        stem = fallback
    stem = stem[:100]
    out = (stem + ext)[:120]
    return out or fallback


def sniff_upload(data: bytes) -> str | None:
    """Retorna 'png'/'jpeg'/.../'pdf' ou None (nao confia em extensao)."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if b"%PDF-" in data[:1024]:
        return "pdf"
    for magic, kind, _ in _MAGIC:
        if data.startswith(magic):
            return kind
    return None


def _kind_family(kind: str | None) -> str | None:
    if kind == "pdf":
        return "pdf"
    if kind in ("png", "jpeg", "gif", "webp", "bmp", "tiff"):
        return "image"
    return None


def _ext_family(ext: str) -> str | None:
    if ext == ".pdf":
        return "pdf"
    if ext in ALLOWED_UPLOAD_EXTS:
        return "image"
    return None


def build_chat_tools(cfg: dict) -> ChatTools:
    ct = cfg.get("chat_tools") or {}
    state_dir = cfg.get("state_dir") or ct.get("state_dir")
    if not state_dir:
        raise ValueError("cfg['state_dir'] e obrigatorio para as tools do chat")
    state_dir = Path(state_dir).expanduser().resolve(strict=False)
    workspace = ct.get("workspace") or cfg.get("workspace")
    if not workspace:
        # default seguro: um diretorio vazio dentro do state_dir, nunca o cwd do
        # agendador (que poderia expor o projeto inteiro sem o operador perceber).
        workspace = state_dir / "chat_workspace"
        Path(workspace).mkdir(parents=True, exist_ok=True)
    upload_root = state_dir / "chat_uploads"
    upload_root.mkdir(parents=True, exist_ok=True)
    tools = ChatTools(
        workspace,
        state_dir=state_dir,
        upload_root=upload_root,
        allow_private_hosts=ct.get("allow_private_hosts") or [],
        vision_models=ct.get("vision_models"),
        limits=ct.get("limits") or {},
        artifact_server=ct.get("artifact_server") or {},
    )
    raw_max = ct.get("upload_max_bytes", DEFAULT_UPLOAD_MAX_BYTES)
    try:
        upload_max = int(raw_max)
    except (TypeError, ValueError):
        upload_max = DEFAULT_UPLOAD_MAX_BYTES
    upload_max = max(1, min(upload_max, MAX_UPLOAD_MAX_BYTES))
    setattr(tools, "upload_max_bytes", upload_max)
    return tools


def register_chat_tools_api(app: FastAPI, cfg: dict, tools: ChatTools | None = None):
    chat_tools = tools or build_chat_tools(cfg)
    app.state.chat_tools = chat_tools
    upload_max = int(getattr(chat_tools, "upload_max_bytes", DEFAULT_UPLOAD_MAX_BYTES))

    @app.get("/api/chat/tools")
    async def list_chat_tools():
        return {
            "tools": tool_schemas(),
            "capabilities": chat_tools.capabilities(),
            "upload": {
                "endpoint": "/api/chat/uploads",
                "max_bytes": upload_max,
                "formats": sorted(ALLOWED_UPLOAD_EXTS),
                "note": "envie o corpo binario cru com ?filename=...&chat_id=...; "
                        "multipart/form-data com campo `file` tambem e aceito",
            },
        }

    @app.post("/api/chat/tools/execute")
    async def execute_chat_tool(request: Request):
        if not local_post_ok(request):
            return _err(403, "origem nao permitida")
        body, problem = await _read_json_limited(request, MAX_TOOL_JSON_BYTES)
        if problem:
            return _err(413 if "grande" in problem else 400, problem)
        name = body.get("name")
        if name not in TOOL_NAMES:
            return _err(400, f"tool invalida; use {list(TOOL_NAMES)}")
        arguments = body.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _err(400, "arguments deve ser um objeto JSON")
        approved = body.get("approved") is True
        token = body.get("approval_token")
        if token is not None and not isinstance(token, str):
            return _err(400, "approval_token deve ser string")
        result = await asyncio.to_thread(
            chat_tools.execute, name, arguments, approved, token)
        return result

    @app.post("/api/chat/vision/image")
    async def chat_vision_image(request: Request):
        """Data URI para `image_url` de um modelo com vision (uso da UI).

        Nao e uma tool: o base64 pode ser grande e nunca deve voltar ao contexto
        do modelo como resultado de tool.
        """
        if not local_post_ok(request):
            return _err(403, "origem nao permitida")
        body, problem = await _read_json_limited(request, 64 * 1024)
        if problem:
            return _err(413 if "grande" in problem else 400, problem)
        path = body.get("path")
        if not isinstance(path, str) or not path.strip():
            return _err(400, "path obrigatorio")
        max_bytes = body.get("max_bytes")
        try:
            return await asyncio.to_thread(chat_tools.image_data_uri, path, max_bytes)
        except ValueError as e:
            return _err(400, str(e))
        except Exception as e:
            return _err(500, f"falha ao preparar imagem: {type(e).__name__}: {e}")

    @app.post("/api/chat/vision/pdf")
    async def chat_vision_pdf(request: Request):
        """Rasteriza PDF em data URIs para modelos com vision (uso da UI)."""
        if not local_post_ok(request):
            return _err(403, "origem nao permitida")
        body, problem = await _read_json_limited(request, 64 * 1024)
        if problem:
            return _err(413 if "grande" in problem else 400, problem)
        path = body.get("path")
        if not isinstance(path, str) or not path.strip():
            return _err(400, "path obrigatorio")
        max_pages = body.get("max_pages")
        dpi = body.get("dpi")
        try:
            return await asyncio.to_thread(
                chat_tools.pdf_pages_data_uris, path, max_pages, dpi)
        except ValueError as e:
            return _err(400, str(e))
        except Exception as e:
            return _err(500, f"falha ao rasterizar PDF: {type(e).__name__}: {e}")

    @app.post("/api/chat/uploads")
    async def upload_chat_file(request: Request):
        if not local_post_ok(request):
            return _err(403, "origem nao permitida")
        q = request.query_params
        chat_id = q.get("chat_id") or "default"
        if not CHAT_ID_RE.match(chat_id):
            return _err(400, "chat_id invalido (use letras, numeros, _ ou -, ate 64)")

        ctype = (request.headers.get("content-type") or "").lower()
        filename = q.get("filename") or request.headers.get("x-filename") or ""
        data: bytes | None = None

        # multipart (drag-drop/file picker classico) e opcional; o corpo cru e o
        # caminho principal para nao exigir dependencia extra no front-end.
        if ctype.startswith("multipart/form-data"):
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > upload_max + 1024 * 1024:
                return _err(413, f"upload grande demais (limite {upload_max} bytes)")
            try:
                form = await request.form()
            except Exception as e:
                return _err(400, f"multipart invalido: {e}")
            upload = None
            for value in form.values():
                if hasattr(value, "filename") and hasattr(value, "read"):
                    upload = value
                    break
            if upload is None:
                return _err(400, "multipart sem campo de arquivo (`file`)")
            filename = filename or getattr(upload, "filename", "") or ""
            data = await upload.read(upload_max + 1)
        else:
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > upload_max:
                return _err(413, f"upload grande demais (limite {upload_max} bytes)")
            buf = bytearray()
            async for chunk in request.stream():
                if not chunk:
                    continue
                if len(buf) + len(chunk) > upload_max:
                    return _err(413, f"upload grande demais (limite {upload_max} bytes)")
                buf += chunk
            data = bytes(buf)

        if not data:
            return _err(400, "arquivo vazio")
        if len(data) > upload_max:
            return _err(413, f"upload grande demais (limite {upload_max} bytes)")

        safe = sanitize_filename(filename or "upload")
        ext = Path(safe).suffix.lower()
        if ext not in ALLOWED_UPLOAD_EXTS:
            return _err(415, f"formato nao aceito; use {sorted(ALLOWED_UPLOAD_EXTS)}")
        kind = sniff_upload(data)
        if _kind_family(kind) is None:
            return _err(415, "conteudo nao reconhecido como imagem ou PDF")
        if _kind_family(kind) != _ext_family(ext):
            return _err(415, f"extensao {ext} nao confere com o conteudo ({kind})")

        root = chat_tools.upload_root
        if root is None:
            return _err(500, "upload_root nao configurado")
        target_dir = (root / chat_id).resolve(strict=False)
        try:
            target_dir.relative_to(root)
        except ValueError:
            return _err(400, "chat_id invalido")
        target_dir.mkdir(parents=True, exist_ok=True)

        target = None
        for i in range(100):
            name = safe if not i else f"{Path(safe).stem}-{i}{ext}"
            candidate = target_dir / name
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            target = candidate
            break
        if target is None:
            return _err(409, "nao consegui escolher nome unico para o upload")

        ref = f"uploads/{chat_id}/{target.name}"
        tool = "pdf_extract" if kind == "pdf" else "image_inspect"
        return {
            "ok": True,
            "chat_id": chat_id,
            "name": target.name,
            "ref": ref,
            "saved_to": str(target),
            "bytes": len(data),
            "sha256": _sha256(data),
            "kind": kind,
            "family": _kind_family(kind),
            "suggested_tool": {"name": tool, "arguments": {"path": ref}},
            "vision": {
                "models": list(getattr(chat_tools, "vision_models", [])),
                "preferred_input": "image_url data URI se o modelo estiver na lista; "
                                   "image_inspect/pdf_extract como fallback",
            },
            "note": "use `ref` nos argumentos das tools; uploads ficam em "
                    "state_dir/chat_uploads e nao sao apagados automaticamente",
        }

    return app


def build_app(cfg: dict) -> FastAPI:
    """App minimo para testes/standalone (sem scheduler, sem GPU)."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    register_chat_tools_api(app, cfg)
    return app
