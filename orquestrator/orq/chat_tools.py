"""Ferramentas do chat (estilo ChatGPT) com aprovacao e limites.

Este modulo e *stand-alone*: nao importa o agendador nem o store, para poder ser
integrado ao dashboard sem mexer em `scheduler.py`, `orq/api.py` ou `orq/store.py`.

Tools implementadas
-------------------
- ``fetch``          GET http/https com protecao SSRF e allowlist explicita.
- ``read_file``      leitura de texto dentro do workspace (cap + deteccao de binario).
- ``write_file``     escrita/sobrescrita com aprovacao e backup (cap).
- ``run_script``     execucao de script do workspace com aprovacao, timeout e env limpo.
- ``pdf_extract``    texto de PDF via pdftotext / pypdf / PyMuPDF.
- ``image_inspect``  metadados/EXIF via Pillow e OCR via tesseract (fallback;
  ``orchestrator``/``planner``/``coder``/``coder3d`` recebem imagem nativa via
  ``image_url`` data URI; ``researcher`` e texto puro).
- ``artifact_create`` publica HTML/arquivos no Artifact Server local (porta 8788)
  e devolve ID e URLs de review/artifact.
- ``artifact_list``  lista artifacts do Artifact Server (projeto/busca/limite).

Contrato de retorno (sempre JSON-serializavel)::

    {"ok": bool, "summary": str, "text": str, "meta": {...}}
    {"ok": False, "approval_required": True, "preview": {...}, ...}

As tools de mutacao/execucao (``write_file`` e ``run_script``) **nunca** executam
sem ``approved=True`` passado por fora dos argumentos da tool. O modelo nao tem
como se auto-aprovar: ``approved`` nao aparece no schema enviado ao backend.

Seguranca: ``run_script`` e execucao de codigo com os privilegios do usuario do
agendador. A aprovacao humana e a fronteira de seguranca; nao e um sandbox de SO.
"""
from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import html.parser
import importlib.util
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urljoin, urlsplit

__all__ = [
    "ChatTools", "ToolError", "TOOL_NAMES", "tool_schemas", "get_tool_schema",
    "DEFAULT_LIMITS", "SUDO_NAMES", "DEFAULT_VISION_MODELS",
]

# Modelos locais com entrada de imagem habilitada (main agent, 2026-11-18).
# O operador pode sobrescrever via `chat_tools.vision_models`; o motor nao
# carrega modelo nenhum. `researcher` (MiroThinker) continua texto puro.
DEFAULT_VISION_MODELS = ("orchestrator", "planner", "coder", "coder3d")

# --------------------------------------------------------------------------- limites
DEFAULT_LIMITS = {
    "fetch_timeout_s": 15.0,
    "fetch_max_bytes": 2 * 1024 * 1024,
    "fetch_max_chars": 20_000,
    "fetch_max_redirects": 3,
    "fetch_public_ports": [80, 443],
    "read_max_bytes": 200 * 1024,
    "read_max_chars": 20_000,
    "write_max_bytes": 1024 * 1024,
    "write_preview_chars": 2_000,
    "write_backup_max_bytes": 10 * 1024 * 1024,
    "run_timeout_s": 60.0,
    "run_output_bytes": 100 * 1024,
    "run_text_chars": 20_000,
    "pdf_max_bytes": 50 * 1024 * 1024,
    "pdf_max_pages": 20,
    "pdf_max_chars": 20_000,
    "pdf_timeout_s": 30.0,
    "pdf_vision_dpi": 120,
    "pdf_vision_max_bytes": 24 * 1024 * 1024,
    "image_max_bytes": 25 * 1024 * 1024,
    "image_max_ocr_chars": 10_000,
    "image_ocr_timeout_s": 30.0,
    "vision_max_bytes": 8 * 1024 * 1024,
    "artifact_max_bytes": 2 * 1024 * 1024,
    "artifact_max_files": 100,
    "artifact_timeout_s": 60.0,
}

TOOL_NAMES = (
    "fetch", "read_file", "write_file", "run_script", "pdf_extract", "image_inspect",
    "artifact_create", "artifact_list",
)
DEFAULT_ARTIFACT_SERVER_URL = "http://127.0.0.1:8788"
DEFAULT_ARTIFACT_SERVER_TOKEN_FILE = "/home/user/strata/services/artifact-server-data/local-api-token"
DEFAULT_ARTIFACT_PROJECT = "prj_default"
SUDO_NAMES = {"sudo", "su", "doas", "pkexec", "gsudo", "runas"}

_HTML_SKIP = {"script", "style", "noscript", "template", "svg", "head"}
_HTML_BLOCK = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}
_TEXT_CT = (
    "text/", "application/json", "application/xml", "application/xhtml+xml",
    "application/javascript", "application/x-javascript", "application/yaml",
    "application/x-yaml", "application/csv",
)


def _clamp_int(value, default: int, low: int, high: int, name: str = "valor") -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} deve ser inteiro")
    return max(low, min(high, value))


def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n... [truncado em {limit} de {len(text)} chars]", True


def _looks_binary(data: bytes) -> bool:
    if not data:
        return False
    if b"\x00" in data:
        return True
    sample = data[:8192]
    control = sum(1 for b in sample if b < 32 and b not in (8, 9, 10, 12, 13))
    return control / len(sample) > 0.30


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


_IMAGE_MIME = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
}


def _sniff_image_kind(data: bytes) -> str | None:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    return None


def _str_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    return [str(x).strip() for x in value if str(x).strip()]


def _json_safe(value, depth: int = 0):
    """Converte EXIF/objetos exoticos em algo que `json.dumps` aceita."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if depth >= 3:
        return str(value)[:300]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")[:300]
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, depth + 1) for v in value[:50]]
    if isinstance(value, dict):
        return {str(k)[:80]: _json_safe(v, depth + 1) for k, v in list(value.items())[:50]}
    return str(value)[:300]


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class ToolError(ValueError):
    """Erro de validacao/uso da tool (mensagem segura para voltar ao modelo)."""


class _HTMLText(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _HTML_SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in _HTML_BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag.lower() in _HTML_BLOCK and not self.skip:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _HTML_SKIP and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag in _HTML_BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip and data:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts).replace("\xa0", " ")
        lines = [re.sub(r"[ \t\f\v]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def html_to_text(markup: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:
        return markup
    return parser.text()


# --------------------------------------------------------------------------- schemas
def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


_SCHEMAS = [
    _schema(
        "fetch",
        "GET a public http/https URL (max 2 MB, 15 s) and return status, content-type "
        "and readable text. Private/loopback addresses are blocked unless explicitly "
        "allowlisted by the operator.",
        {
            "url": {"type": "string", "description": "Absolute http:// or https:// URL."},
        },
        ["url"],
    ),
    _schema(
        "read_file",
        "Read a UTF-8 text file inside the workspace (max 200 KB; binary files are "
        "reported, not dumped). Relative paths only.",
        {
            "path": {"type": "string", "description": "Path relative to the workspace root."},
        },
        ["path"],
    ),
    _schema(
        "write_file",
        "Create or overwrite a UTF-8 text file inside the workspace (max 1 MB). "
        "Requires explicit human approval; existing files are backed up first.",
        {
            "path": {"type": "string", "description": "Path relative to the workspace root."},
            "content": {"type": "string", "description": "Complete new file content (UTF-8)."},
        },
        ["path", "content"],
    ),
    _schema(
        "run_script",
        "Run an executable script inside the workspace with an explicit human "
        "approval (max 60 s). stdin is closed; stdout/stderr are capped; environment "
        "is sanitized. Use either path+args or argv, not both.",
        {
            "path": {"type": "string", "description": "Executable path relative to the workspace root."},
            "args": {
                "type": "array", "items": {"type": "string"},
                "description": "Arguments passed verbatim to the script (no shell).",
            },
            "argv": {
                "type": "array", "items": {"type": "string"},
                "description": "Alternative full argv; argv[0] must be inside the workspace.",
            },
            "cwd": {
                "type": "string",
                "description": "Optional working directory inside the workspace (default: root).",
            },
            "timeout_s": {
                "type": "number",
                "description": "Optional timeout in seconds (clamped to the operator limit, 60 s).",
            },
        },
        [],
    ),
    _schema(
        "pdf_extract",
        "Extract text from a PDF inside the workspace (max 20 pages / 50 MB). "
        "Uses pdftotext, pypdf or PyMuPDF, whichever is available.",
        {
            "path": {"type": "string", "description": "PDF path relative to the workspace root."},
            "max_pages": {
                "type": "integer", "minimum": 1, "maximum": 20,
                "description": "Maximum pages to extract (default 20).",
            },
            "backend": {
                "type": "string", "enum": ["pdftotext", "pypdf", "pymupdf"],
                "description": "Optional extraction backend; default picks the first available.",
            },
        },
        ["path"],
    ),
    _schema(
        "image_inspect",
        "Fallback for text-only models: inspect an image inside the workspace "
        "(dimensions/format/EXIF via Pillow and OCR via tesseract when available). "
        "If the selected model has vision, send the image directly as an image_url "
        "data URI instead of using this tool.",
        {
            "path": {"type": "string", "description": "Image path relative to the workspace root."},
            "ocr": {
                "type": "boolean",
                "description": "Run tesseract OCR when available (default true).",
            },
        },
        ["path"],
    ),
    _schema(
        "artifact_create",
        "Publish an immutable HTML/file artifact on the local Artifact Server and "
        "return its artifact/review URLs. Use this when the user asks for a report, "
        "prototype, dashboard, design doc or any browser-viewable deliverable. "
        "Provide either one complete `html` document or a `files` list (text or "
        "base64). New versions are not supported by this tool.",
        {
            "title": {"type": "string", "description": "Artifact title (1-200 chars)."},
            "description": {
                "type": "string",
                "description": "Short description for the chat/model; also returned in metadata.",
            },
            "html": {
                "type": "string",
                "description": "Complete HTML (or HTML fragment) published as index.html.",
            },
            "files": {
                "type": "array",
                "description": "Multi-file publication. Paths are relative and portable.",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "e.g. index.html, style.css, app.js"},
                        "content": {"type": "string", "description": "UTF-8 text or base64 bytes."},
                        "encoding": {
                            "type": "string", "enum": ["text", "base64"],
                            "description": "Encoding of content (default text).",
                        },
                    },
                    "required": ["path", "content"],
                },
            },
            "project": {
                "type": "string",
                "description": "Project id (prj_...) or name; a missing name creates the project.",
            },
            "tags": {
                "type": "array", "items": {"type": "string"},
                "description": "Optional tags (max 20 tags, 40 chars each).",
            },
            "entry": {
                "type": "string",
                "description": "Entry file for multi-file artifacts (default index.html).",
            },
            "routing": {
                "type": "string", "enum": ["static", "spa"],
                "description": "static (default) or spa fallback to the entry file.",
            },
            "public": {
                "type": "boolean",
                "description": "Allow link access without sign-in (default false).",
            },
        },
        ["title"],
    ),
    _schema(
        "artifact_list",
        "List artifacts published on the local Artifact Server. Returns id, name, "
        "project, version count, creation date and links.",
        {
            "project": {
                "type": "string",
                "description": "Optional project id (prj_...) or name.",
            },
            "search": {"type": "string", "description": "Optional case-insensitive title search."},
            "limit": {
                "type": "integer", "minimum": 1, "maximum": 100,
                "description": "Maximum artifacts to return (default 20).",
            },
        },
        [],
    ),
]


def tool_schemas() -> list[dict]:
    """Schemas no formato OpenAI/llama.cpp (lista para o campo `tools`)."""
    return copy.deepcopy(_SCHEMAS)


def get_tool_schema(name: str) -> dict | None:
    for schema in _SCHEMAS:
        if schema["function"]["name"] == name:
            return copy.deepcopy(schema)
    return None


# --------------------------------------------------------------------------- engine
class ChatTools:
    def __init__(
        self,
        workspace: str | Path,
        *,
        state_dir: str | Path | None = None,
        upload_root: str | Path | None = None,
        backup_dir: str | Path | None = None,
        allow_private_hosts: list[str] | None = None,
        vision_models: list[str] | None = None,
        limits: dict | None = None,
        artifact_server: dict | None = None,
    ):
        ws = Path(workspace).expanduser()
        if not ws.exists():
            raise ValueError(f"workspace nao existe: {ws}")
        if not ws.is_dir():
            raise ValueError(f"workspace nao e diretorio: {ws}")
        self.workspace = ws.resolve(strict=True)
        self.roots: dict[str, Path] = {"workspace": self.workspace}

        self.state_dir: Path | None = None
        if state_dir is not None:
            sd = Path(state_dir).expanduser().resolve(strict=False)
            sd.mkdir(parents=True, exist_ok=True)
            self.state_dir = sd

        if upload_root is not None:
            ur = Path(upload_root).expanduser().resolve(strict=False)
            ur.mkdir(parents=True, exist_ok=True)
            if not ur.is_dir():
                raise ValueError(f"upload_root nao e diretorio: {ur}")
            self.roots["uploads"] = ur
        self.upload_root = self.roots.get("uploads")

        self.backup_dir = Path(backup_dir).expanduser().resolve(strict=False) if backup_dir else \
            ((self.state_dir / "chat_backups") if self.state_dir else (self.workspace / ".orq_backups"))

        self.allow_private_hosts = [x.lower() for x in _str_list(allow_private_hosts) if x.strip()]
        self.vision_models = _str_list(vision_models) if vision_models is not None \
            else list(DEFAULT_VISION_MODELS)
        self.limits = dict(DEFAULT_LIMITS)
        for k, v in (limits or {}).items():
            if k in self.limits and v is not None:
                self.limits[k] = v
        # valida limites numericos obvios
        for key in ("fetch_timeout_s", "run_timeout_s", "pdf_timeout_s", "image_ocr_timeout_s"):
            self.limits[key] = max(0.1, float(self.limits[key]))
        for key in ("fetch_max_bytes", "fetch_max_chars", "read_max_bytes", "read_max_chars",
                    "write_max_bytes", "write_preview_chars", "write_backup_max_bytes",
                    "run_output_bytes", "run_text_chars",
                    "pdf_max_bytes", "pdf_max_chars", "image_max_bytes", "image_max_ocr_chars",
                    "vision_max_bytes", "pdf_vision_max_bytes"):
            self.limits[key] = max(1, int(self.limits[key]))
        self.limits["fetch_max_redirects"] = max(0, int(self.limits["fetch_max_redirects"]))
        self.limits["pdf_max_pages"] = max(1, min(20, int(self.limits["pdf_max_pages"])))
        self.limits["fetch_public_ports"] = [int(p) for p in self.limits["fetch_public_ports"]]
        self.limits["artifact_max_bytes"] = max(1, int(self.limits["artifact_max_bytes"]))
        self.limits["artifact_max_files"] = max(1, min(1000, int(self.limits["artifact_max_files"])))

        artifact_cfg = dict(artifact_server or {})
        self.artifact_server_url = str(
            artifact_cfg.get("url") or DEFAULT_ARTIFACT_SERVER_URL).rstrip("/")
        self.artifact_server_token_file = artifact_cfg.get("token_file") or \
            (None if artifact_cfg.get("token") else DEFAULT_ARTIFACT_SERVER_TOKEN_FILE)
        self.artifact_server_token = artifact_cfg.get("token")
        self.artifact_project = str(
            artifact_cfg.get("project_id") or DEFAULT_ARTIFACT_PROJECT)
        self.artifact_timeout_s = max(
            1.0, float(artifact_cfg.get("timeout_s") or self.limits["artifact_timeout_s"]))

        self._tmp = (self.state_dir / "chat_tmp") if self.state_dir else Path(tempfile.gettempdir())
        self._tmp.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- helpers
    def _resolve_path(self, raw, *, must_exist: bool = False, expect: str = "file") -> tuple[str, Path, str]:
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("path obrigatorio (string nao vazia)")
        if "\x00" in raw:
            raise ToolError("path invalido")
        p = Path(raw.strip())
        if p.is_absolute():
            raise ToolError("path deve ser relativo ao workspace (paths absolutos negados)")
        parts = p.parts
        if not parts:
            raise ToolError("path vazio")
        alias = "workspace"
        rel_parts = parts
        if parts[0] in self.roots:
            alias = parts[0]
            rel_parts = parts[1:]
        if not rel_parts or rel_parts in ((".",),):
            raise ToolError("path vazio")
        if any(part in ("..",) for part in rel_parts):
            raise ToolError("path traversal negado ('..')")
        rel = Path(*rel_parts)
        base = self.roots[alias]
        candidate = base / rel
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as e:
            raise ToolError(f"path invalido: {e}") from None
        if not _is_within(resolved, base):
            raise ToolError(f"path fora do root '{alias}' (inclusive symlinks)")
        if must_exist and not resolved.exists():
            raise ToolError(f"arquivo nao encontrado: {alias}/{rel.as_posix()}")
        if resolved.exists():
            if expect == "file" and not resolved.is_file():
                raise ToolError(f"nao e arquivo regular: {alias}/{rel.as_posix()}")
            if expect == "dir" and not resolved.is_dir():
                raise ToolError(f"nao e diretorio: {alias}/{rel.as_posix()}")
        elif expect == "dir":
            raise ToolError(f"diretorio nao encontrado: {alias}/{rel.as_posix()}")
        return alias, resolved, rel.as_posix()

    def _display(self, alias: str, rel: str) -> str:
        return f"{alias}/{rel}" if alias != "workspace" else rel

    def _env(self, *, extra: dict | None = None) -> dict:
        path = os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
        env = {
            "PATH": path,
            "HOME": str(self.workspace),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
            "TMPDIR": str(self._tmp),
            "OMP_THREAD_LIMIT": "1",
        }
        if extra:
            for k, v in extra.items():
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(k)):
                    env[str(k)] = str(v)
        return env

    def _approval_token(self, name: str, args: dict, extra: dict | None = None) -> str:
        payload = json.dumps(
            {"tool": name, "args": args, "extra": extra or {}},
            sort_keys=True, ensure_ascii=False, default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def _approval(self, summary: str, preview: dict, token: str, text: str = "") -> dict:
        return {
            "ok": False,
            "approval_required": True,
            "summary": summary,
            "text": text,
            "preview": preview,
            "meta": {"approval_token": token},
        }

    def _error(self, summary: str, **meta) -> dict:
        return {"ok": False, "summary": summary, "text": "", "error": summary, "meta": meta}

    def _result(self, summary: str, text: str = "", **meta) -> dict:
        return {"ok": True, "summary": summary, "text": text, "meta": meta}

    # ---------------------------------------------------------------- artifacts
    def _artifact_base(self) -> str:
        raw = str(self.artifact_server_url or "").strip().rstrip("/")
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError as e:
            raise ToolError(f"artifact_server.url invalida: {e}") from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ToolError("artifact_server.url deve ser http(s)://host[:porta]")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ToolError("artifact_server.url nao aceita credenciais/query/fragment")
        if parts.path not in ("", "/"):
            raise ToolError("artifact_server.url deve ser uma origem, sem path")
        return raw

    def _artifact_token_value(self) -> str:
        if self.artifact_server_token:
            return str(self.artifact_server_token).strip()
        if not self.artifact_server_token_file:
            raise ToolError("Artifact Server sem token configurado "
                            "(chat_tools.artifact_server.token_file)")
        path = Path(self.artifact_server_token_file).expanduser()
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ToolError(f"nao foi possivel ler o token do Artifact Server: {e}") from None
        if not token:
            raise ToolError(f"token do Artifact Server vazio: {path}")
        return token

    def _artifact_http(self, method: str, url: str, *, json_body=None,
                       content: bytes | None = None, content_type: str | None = None,
                       extra_headers: dict | None = None, expect_json: bool = True):
        base = self._artifact_base()
        try:
            target = urlsplit(url)
        except ValueError as e:
            raise ToolError(f"URL do Artifact Server invalida: {e}") from None
        if target.scheme not in ("http", "https") or not target.hostname:
            raise ToolError("URL do Artifact Server invalida")
        allowed = urlsplit(base)
        if f"{target.scheme}://{target.netloc}".lower() != \
                f"{allowed.scheme}://{allowed.netloc}".lower():
            raise ToolError("Artifact Server devolveu uma URL em outra origem; upload cancelado")
        headers = {
            "Authorization": f"Bearer {self._artifact_token_value()}",
            "Accept": "application/json",
            "User-Agent": "orquestrator-artifact-tool/1.0 (local)",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update({str(k): str(v) for k, v in extra_headers.items()})
        import httpx
        timeout = self.artifact_timeout_s
        try:
            with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(timeout),
                              trust_env=False, headers=headers) as client:
                resp = client.request(method, url, json=json_body, content=content)
        except httpx.HTTPError as e:
            raise ToolError(f"Artifact Server inacessivel ({base}): {type(e).__name__}: {e}") from None
        body = resp.content
        if not (200 <= resp.status_code < 300):
            detail = ""
            try:
                payload = resp.json()
                err = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(err, dict):
                    detail = f": {err.get('code') or ''} {err.get('message') or ''}".strip()
            except Exception:
                detail = f": {body[:300].decode('utf-8', 'replace')}"
            raise ToolError(f"Artifact Server recusou {method} {urlsplit(url).path} "
                            f"(HTTP {resp.status_code}){detail}")
        if not expect_json:
            return resp
        try:
            return resp.json()
        except Exception:
            raise ToolError("Artifact Server devolveu uma resposta que nao e JSON") from None

    def _artifact_api(self, method: str, path: str, *, json_body=None):
        base = self._artifact_base()
        url = base + (path if path.startswith("/") else "/" + path)
        return self._artifact_http(method, url, json_body=json_body)

    def _artifact_projects(self) -> list[dict]:
        payload = self._artifact_api("GET", "/api/v1/projects")
        projects = payload.get("projects") if isinstance(payload, dict) else None
        return [p for p in projects if isinstance(p, dict)] if isinstance(projects, list) else []

    def _artifact_project_id(self, raw) -> str | None:
        value = str(raw or self.artifact_project or "").strip()
        if not value:
            return None
        if value.startswith("prj_"):
            return value
        folded = value.casefold()
        projects = self._artifact_projects()
        for project in projects:
            if str(project.get("id", "")).casefold() == folded or \
                    str(project.get("name", "")).casefold() == folded:
                return str(project.get("id"))
        created = self._artifact_api("POST", "/api/v1/projects", json_body={"name": value})
        project = created.get("project") if isinstance(created, dict) else None
        if not isinstance(project, dict) or not project.get("id"):
            raise ToolError("Artifact Server nao devolveu o projeto criado")
        return str(project["id"])

    @staticmethod
    def _artifact_media_type(rel: str) -> str:
        ext = Path(rel).suffix.lower()
        return {
            ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".mjs": "text/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".md": "text/markdown; charset=utf-8",
            ".txt": "text/plain; charset=utf-8",
            ".csv": "text/csv; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".avif": "image/avif",
            ".pdf": "application/pdf",
            ".mp4": "video/mp4",
            ".webm": "video/webm",
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".woff2": "font/woff2",
            ".wasm": "application/wasm",
            ".xml": "application/xml; charset=utf-8",
        }.get(ext, "application/octet-stream")

    @staticmethod
    def _artifact_clean_path(raw) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("cada arquivo precisa de um path nao vazio")
        value = raw.strip().replace("\\", "/")
        if len(value) > 1024:
            raise ToolError(f"path de artifact longo demais: {value[:80]}")
        if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
            raise ToolError(f"path de artifact deve ser relativo: {value}")
        if "\x00" in value or re.search(r"[\x00-\x1f]", value):
            raise ToolError("path de artifact contem caracteres de controle")
        parts = [p for p in value.split("/")]
        if any(p in ("", ".", "..") for p in parts):
            raise ToolError(f"path de artifact invalido: {value}")
        if any(p.startswith(".") for p in parts):
            raise ToolError(f"path de artifact nao pode ter segmento oculto: {value}")
        return "/".join(parts)

    def _artifact_collect_files(self, args: dict) -> tuple[list[tuple[str, bytes, str]], str]:
        max_files = int(self.limits["artifact_max_files"])
        max_bytes = int(self.limits["artifact_max_bytes"])
        collected: dict[str, bytes] = {}
        html = args.get("html")
        raw_files = args.get("files")
        if html is not None:
            if not isinstance(html, str) or not html.strip():
                raise ToolError("html deve ser uma string nao vazia")
            collected["index.html"] = html.encode("utf-8")
        if raw_files is not None:
            if not isinstance(raw_files, list):
                raise ToolError("files deve ser uma lista")
            if len(raw_files) > max_files:
                raise ToolError(f"files demais ({len(raw_files)}; limite {max_files})")
            for index, item in enumerate(raw_files):
                if not isinstance(item, dict):
                    raise ToolError(f"files[{index}] deve ser um objeto")
                rel = self._artifact_clean_path(item.get("path"))
                if rel in collected:
                    raise ToolError(f"arquivo duplicado: {rel}")
                content = item.get("content")
                if not isinstance(content, str):
                    raise ToolError(f"files[{index}].content deve ser string")
                encoding = str(item.get("encoding") or "text").lower()
                if encoding == "base64":
                    try:
                        data = base64.b64decode(content.encode("ascii"), validate=True)
                    except Exception:
                        raise ToolError(f"files[{index}].content nao e base64 valido") from None
                elif encoding == "text":
                    data = content.encode("utf-8")
                else:
                    raise ToolError(f"files[{index}].encoding deve ser text ou base64")
                collected[rel] = data
        if not collected:
            raise ToolError("informe html ou files para publicar o artifact")
        if len(collected) > max_files:
            raise ToolError(f"artifact com arquivos demais ({len(collected)}; limite {max_files})")
        total = sum(len(data) for data in collected.values())
        if total > max_bytes:
            raise ToolError(f"artifact grande demais ({total} bytes; limite {max_bytes})")
        raw_entry = args.get("entry")
        if raw_entry is not None:
            entry = self._artifact_clean_path(raw_entry)
            if entry not in collected:
                raise ToolError(f"entry nao existe no artifact: {entry}")
        elif "index.html" in collected:
            entry = "index.html"
        else:
            entry = next(iter(collected))
        files = [(rel, data, self._artifact_media_type(rel))
                 for rel, data in collected.items()]
        return files, entry

    @staticmethod
    def _artifact_clean_tags(raw) -> list[str]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ToolError("tags deve ser uma lista de strings")
        tags: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                raise ToolError("tags deve ser uma lista de strings")
            tag = re.sub(r"\s+", " ", item).strip()
            if not tag:
                continue
            if len(tag) > 40 or re.search(r"[\x00-\x1f\x7f]", tag):
                raise ToolError(f"tag invalida (1-40 chars, sem controle): {tag[:50]!r}")
            if tag not in tags:
                tags.append(tag)
        if len(tags) > 20:
            raise ToolError("no maximo 20 tags por artifact")
        return tags

    def _tool_artifact_create(self, args: dict, approved: bool, token: str | None) -> dict:
        title = str(args.get("title") or "").strip()
        if not title:
            raise ToolError("title obrigatorio")
        if len(title) > 200:
            raise ToolError("title deve ter no maximo 200 chars")
        description = args.get("description")
        description = str(description).strip() if description is not None else ""
        routing = str(args.get("routing") or "static").lower()
        if routing not in ("static", "spa"):
            raise ToolError("routing deve ser static ou spa")
        files, entry = self._artifact_collect_files(args)
        project_id = self._artifact_project_id(args.get("project"))
        tags = self._artifact_clean_tags(args.get("tags"))
        public = args.get("public") is True

        manifest = []
        for rel, data, media_type in files:
            manifest.append({
                "mediaType": media_type,
                "path": rel,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            })
        upload_body = {
            "entryPath": entry,
            "files": manifest,
            "routingMode": routing,
        }
        if project_id:
            upload_body["projectId"] = project_id
        upload = self._artifact_api("POST", "/api/v1/uploads", json_body=upload_body)
        if not isinstance(upload, dict) or not isinstance(upload.get("files"), list):
            raise ToolError("Artifact Server devolveu um plano de upload invalido")
        planned = {str(item.get("path")): item for item in upload["files"]
                   if isinstance(item, dict)}
        if set(planned) != {rel for rel, _, _ in files}:
            raise ToolError("plano de upload nao corresponde aos arquivos enviados")
        for rel, data, media_type in files:
            item = planned[rel]
            if int(item.get("size", -1)) != len(data):
                raise ToolError(f"plano de upload com tamanho divergente para {rel}")
            self._artifact_http(
                "PUT", str(item.get("uploadUrl")),
                content=data, content_type=media_type,
                extra_headers={"Content-Length": str(len(data))},
            )
        target = {
            "accessSetting": "public_link" if public else "account_required",
            "kind": "new_artifact",
            "name": title,
            "tags": tags,
        }
        result = self._artifact_http(
            "POST", str(upload.get("commitUrl")),
            json_body={"target": target},
            extra_headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        if not isinstance(result, dict):
            raise ToolError("Artifact Server nao devolveu o artifact publicado")
        artifact = result.get("artifact") if isinstance(result.get("artifact"), dict) else {}
        version = result.get("version") if isinstance(result.get("version"), dict) else {}
        links = result.get("links") if isinstance(result.get("links"), dict) else {}
        artifact_id = str(artifact.get("id") or "")
        version_id = str(version.get("id") or "")
        if not artifact_id:
            raise ToolError("Artifact Server nao devolveu o ID do artifact")
        summary = (f"artifact '{title}' publicado (v{version.get('number', '?')}) · "
                   f"{len(files)} arquivo(s) · {artifact_id}")
        text = "\n".join([
            f"Title: {title}",
            f"Project: {project_id or '(default)'}",
            f"Artifact: {artifact_id}",
            f"Version: {version_id}",
            f"Review: {links.get('review', '')}",
            f"Artifact URL: {links.get('artifact', '')}",
            f"Content: {links.get('version', '')}",
        ])
        return self._result(
            summary, text,
            description=description,
            artifact_id=artifact_id,
            version_id=version_id,
            version_number=version.get("number"),
            project_id=project_id,
            entry=entry,
            routing=routing,
            files=[{"path": rel, "bytes": len(data), "media_type": mt}
                   for rel, data, mt in files],
            tags=tags,
            public=public,
            review_url=links.get("review"),
            artifact_url=links.get("artifact"),
            version_url=links.get("version"),
            replayed=bool(result.get("replayed")),
        )

    def _tool_artifact_list(self, args: dict, approved: bool, token: str | None) -> dict:
        try:
            limit = _clamp_int(args.get("limit"), 20, 1, 100, "limit")
        except ToolError:
            raise
        project_id = None
        raw_project = args.get("project")
        if raw_project is None or not str(raw_project).strip():
            raw_project = self.artifact_project
        if raw_project is not None and str(raw_project).strip():
            project_id = self._artifact_project_id(raw_project)
        query = [f"limit={limit}"]
        if project_id:
            query.append(f"projectId={project_id}")
        search = args.get("search")
        if search:
            from urllib.parse import quote
            query.append("search=" + quote(str(search), safe=""))
        payload = self._artifact_api("GET", "/api/v1/artifacts?" + "&".join(query))
        artifacts = payload.get("artifacts") if isinstance(payload, dict) else None
        if not isinstance(artifacts, list):
            raise ToolError("Artifact Server devolveu uma lista invalida")
        projects = {str(p.get("id")): p for p in self._artifact_projects()}
        rows = []
        for item in artifacts:
            artifact = item.get("artifact") if isinstance(item, dict) else None
            if not isinstance(artifact, dict):
                continue
            project = projects.get(str(artifact.get("projectId")), {})
            rows.append({
                "id": artifact.get("id"),
                "name": artifact.get("name"),
                "project_id": artifact.get("projectId"),
                "project": project.get("name"),
                "version_count": item.get("versionCount"),
                "comment_count": item.get("commentCount"),
                "created_at": artifact.get("createdAt"),
                "tags": artifact.get("tags") or [],
                "artifact_url": (item.get("links") or {}).get("artifact"),
            })
        lines = [f"{row['name']} · {row['id']} · projeto {row['project'] or row['project_id']} · "
                 f"v{row['version_count']} · {row['created_at']}"
                 for row in rows]
        summary = f"{len(rows)} artifact(s) no Artifact Server"
        return self._result(summary, "\n".join(lines), artifacts=rows, count=len(rows))

    def capabilities(self) -> dict:
        pdf = _pdf_backends()
        pillow = importlib.util.find_spec("PIL") is not None
        tesseract = shutil.which("tesseract")
        return {
            "workspace": str(self.workspace),
            "roots": {k: str(v) for k, v in self.roots.items()},
            "limits": copy.deepcopy(self.limits),
            "fetch": {
                "allow_private_hosts": list(self.allow_private_hosts),
                "public_ports": list(self.limits["fetch_public_ports"]),
                "ssrf": "loopback/privado/link-local/reservado bloqueado por padrao",
            },
            "pdf": {
                "available": pdf,
                "missing": [b for b in ("pdftotext", "pypdf", "pymupdf") if b not in pdf],
            },
            "image": {
                "pillow": pillow,
                "tesseract": bool(tesseract),
                "ocr": bool(tesseract),
                "tool_uses_vision": False,
                "vision_models": list(self.vision_models),
                "vision_available": bool(self.vision_models),
                "preferred_input": "image_url com data URI para modelos em vision_models; "
                                   "image_inspect (EXIF+OCR) como fallback em modelos de texto",
                "note": "orchestrator, planner, coder e coder3d tem vision local; researcher "
                        "(MiroThinker) e texto puro. image_inspect nao carrega VLM: ele entrega "
                        "metadados/EXIF e OCR.",
            },
            "artifacts": {
                "server": self.artifact_server_url,
                "token_configured": bool(self.artifact_server_token or
                                         self.artifact_server_token_file),
                "default_project": self.artifact_project,
                "max_bytes": self.limits["artifact_max_bytes"],
                "max_files": self.limits["artifact_max_files"],
                "tools": ["artifact_create", "artifact_list"],
                "note": "publica no Artifact Server local; abre/baixa pela galeria do "
                        "Open WebUI (aba Artifacts) ou pelas URLs retornadas",
            },
            "approval": {
                "required_for": ["write_file", "run_script"],
                "auto_execute": ["fetch", "read_file", "pdf_extract", "image_inspect",
                                 "artifact_create", "artifact_list"],
                "field": "approved (fora dos argumentos da tool)",
            },
        }

    # ---------------------------------------------------------------- dispatch
    def execute(self, name: str, arguments=None, approved: bool = False,
                approval_token: str | None = None) -> dict:
        if name not in TOOL_NAMES:
            return self._error(f"tool desconhecida: {name!r}; use {list(TOOL_NAMES)}")
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            return self._error("arguments deve ser um objeto JSON")
        fn = getattr(self, f"_tool_{name}")
        try:
            return fn(args, bool(approved), approval_token)
        except ToolError as e:
            return self._error(str(e))
        except (OSError, ValueError) as e:
            return self._error(f"{type(e).__name__}: {e}")
        except Exception as e:                      # nunca derruba o endpoint
            return self._error(f"falha interna em {name}: {type(e).__name__}: {e}")

    def execute_call(self, call: dict, approved: bool = False,
                     approval_token: str | None = None) -> dict:
        """Executa um `tool_call` no formato OpenAI/llama.cpp."""
        if not isinstance(call, dict):
            return self._error("tool_call invalido")
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        name = fn.get("name")
        raw = fn.get("arguments", {})
        if isinstance(raw, str):
            if len(raw) > 1_000_000:
                return self._error("arguments grandes demais")
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as e:
                return self._error(f"arguments nao e JSON valido: {e}")
        result = self.execute(name, raw, approved=approved, approval_token=approval_token)
        result.setdefault("meta", {})["tool_call_id"] = call.get("id")
        return result

    # ---------------------------------------------------------------- fetch
    def _parse_fetch_url(self, raw) -> tuple[str, str, int]:
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("url obrigatoria")
        url = raw.strip()
        if len(url) > 4096:
            raise ToolError("url longa demais")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as e:
            raise ToolError(f"url invalida: {e}") from None
        if parts.scheme not in ("http", "https"):
            raise ToolError("apenas http:// e https:// sao permitidos")
        if not parts.hostname:
            raise ToolError("url sem host")
        if parts.username or parts.password:
            raise ToolError("url com credenciais embutidas negada")
        port = port or (443 if parts.scheme == "https" else 80)
        host = parts.hostname.rstrip(".").lower()
        if not host:
            raise ToolError("url sem host")
        return url, host, port

    def _resolve_ips(self, host: str, port: int) -> list[ipaddress._BaseAddress]:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise ToolError(f"DNS falhou para {host}: {e}") from None
        ips = []
        for info in infos:
            try:
                ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
            except ValueError:
                continue
            if ip not in ips:
                ips.append(ip)
        if not ips:
            raise ToolError(f"nenhum IP resolvido para {host}")
        return ips

    @staticmethod
    def _ip_blocked(ip) -> bool:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local \
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified

    def _allow_entry(self, entry: str, host: str, port: int, ips) -> str:
        """Retorna 'host' (confianca total), 'ip' (CIDR) ou ''."""
        e = entry.strip().lower()
        if not e:
            return ""
        if "/" in e:
            try:
                net = ipaddress.ip_network(e, strict=False)
            except ValueError:
                return ""
            for ip in ips:
                check = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
                if check.version != net.version or check not in net:
                    return ""
            return "ip"
        # host:port (IPv4/hostname). IPv6 literal com porta fica explicito como [::1]:8787.
        if e.startswith("["):
            hostpart, _, portpart = e.partition("]:")
            hostpart = hostpart.lstrip("[")
            if portpart.isdigit() and int(portpart) == port and hostpart == host:
                return "host"
        elif e.count(":") == 1 and e.rsplit(":", 1)[1].isdigit():
            h, p = e.rsplit(":", 1)
            if h == host and int(p) == port:
                return "host"
        if e == host:
            return "host"
        return ""

    def _check_fetch_target(self, url: str) -> tuple[str, str, int, list]:
        url, host, port = self._parse_fetch_url(url)
        ips = self._resolve_ips(host, port)
        kind = ""
        for entry in self.allow_private_hosts:
            kind = self._allow_entry(entry, host, port, ips) or kind
            if kind == "host":
                break
        blocked = [ip for ip in ips if self._ip_blocked(ip)]
        if blocked and kind != "host" and kind != "ip":
            shown = ", ".join(str(ip) for ip in blocked[:3])
            raise ToolError(
                f"fetch bloqueado (SSRF): {host} resolve para endereco privado/reservado ({shown}); "
                "adicione o host a allowlist do operador se for intencional")
        if kind != "host" and port not in self.limits["fetch_public_ports"]:
            raise ToolError(f"porta {port} nao permitida para fetch publico; allowlist necessaria")
        return url, host, port, ips

    def _tool_fetch(self, args: dict, approved: bool, token: str | None) -> dict:
        current, host, port = self._parse_fetch_url(args.get("url"))
        current, host, port, _ = self._check_fetch_target(current)
        max_bytes = self.limits["fetch_max_bytes"]
        max_chars = self.limits["fetch_max_chars"]
        redirects = self.limits["fetch_max_redirects"]
        timeout = self.limits["fetch_timeout_s"]

        import httpx

        headers = {
            "User-Agent": "orquestrator-chat-tools/1.0 (local)",
            "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.5",
        }
        seen = {current}
        status = ctype = None
        body = b""
        truncated = False
        final_url = current
        try:
            with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
                              trust_env=False, headers=headers) as client:
                for hop in range(redirects + 1):
                    with client.stream("GET", current) as resp:
                        status = resp.status_code
                        ctype = resp.headers.get("content-type", "") or ""
                        if status in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                            if hop >= redirects:
                                raise ToolError(f"redirects demais (>{redirects})")
                            nxt = urljoin(current, resp.headers["location"])
                            nxt, _, _, _ = self._check_fetch_target(nxt)
                            if nxt in seen:
                                raise ToolError("loop de redirect")
                            seen.add(nxt)
                            current = nxt
                            continue
                        final_url = current
                        chunks: list[bytes] = []
                        total = 0
                        for chunk in resp.iter_bytes():
                            if not chunk:
                                continue
                            take = max_bytes - total
                            if take <= 0:
                                truncated = True
                                break
                            chunks.append(chunk[:take])
                            total += min(len(chunk), take)
                            if len(chunk) > take:
                                truncated = True
                                break
                        body = b"".join(chunks)
                        if total >= max_bytes:
                            truncated = True
                        break
        except httpx.HTTPError as e:
            return self._error(f"fetch falhou: {type(e).__name__}: {e}", url=final_url)

        charset = None
        m = re.search(r"charset=([A-Za-z0-9._-]+)", ctype, re.I)
        if m:
            charset = m.group(1)
        try:
            raw_text = body.decode(charset or "utf-8", errors="replace")
        except LookupError:
            raw_text = body.decode("utf-8", errors="replace")

        ctype_l = ctype.lower()
        is_html = "html" in ctype_l or (not ctype_l and raw_text.lstrip().lower().startswith(("<!doctype html", "<html")))
        is_text = any(ctype_l.startswith(t) for t in _TEXT_CT) \
            or ctype_l.endswith(("+json", "+xml")) or is_html
        extracted = html_to_text(raw_text) if is_html else raw_text
        # content-type nao-texto e binario por definicao; sem content-type, o sniff decide.
        binary = bool(body) and (not is_text or (not ctype_l and _looks_binary(body)))
        if binary:
            extracted = ""
        extracted, text_truncated = _clip(extracted, max_chars)
        ok = 200 <= status < 400
        summary = f"HTTP {status} {ctype or 'sem content-type'} · {len(body)} bytes"
        if truncated:
            summary += " (corpo truncado)"
        if binary:
            summary += " · corpo binario nao exibido"
        if not ok:
            summary = f"fetch retornou HTTP {status}: {final_url}"
        text_out = extracted if extracted else ("[corpo binario omitido]" if binary else "")
        return {
            "ok": ok,
            "summary": summary,
            "text": text_out,
            "error": None if ok else f"HTTP {status}",
            "meta": {
                "url": final_url,
                "requested_url": args.get("url"),
                "status": status,
                "content_type": ctype,
                "bytes": len(body),
                "truncated": truncated,
                "text_truncated": text_truncated,
                "binary": binary,
                "html_to_text": is_html,
            },
        }

    # ---------------------------------------------------------------- read_file
    def _tool_read_file(self, args: dict, approved: bool, token: str | None) -> dict:
        alias, path, rel = self._resolve_path(args.get("path"), must_exist=True, expect="file")
        max_bytes = self.limits["read_max_bytes"]
        size = path.stat().st_size
        with path.open("rb") as f:
            data = f.read(max_bytes + 1)
        truncated = len(data) > max_bytes
        data = data[:max_bytes]
        binary = _looks_binary(data)
        shown = self._display(alias, rel)
        if binary:
            return self._result(
                f"{shown}: arquivo binario ({size} bytes); use pdf_extract/image_inspect ou read_file em outro arquivo",
                "", path=shown, bytes=size, truncated=truncated, binary=True,
            )
        text = _decode_text(data)
        text, text_truncated = _clip(text, self.limits["read_max_chars"])
        summary = f"{shown}: {size} bytes, {text.count(chr(10)) + 1 if text else 0} linhas"
        if truncated:
            summary += f" (lido ate {max_bytes} bytes)"
        return self._result(
            summary, text, path=shown, bytes=size, bytes_read=len(data),
            truncated=truncated, text_truncated=text_truncated, binary=False,
        )

    # ---------------------------------------------------------------- write_file
    def _tool_write_file(self, args: dict, approved: bool, token: str | None) -> dict:
        alias, path, rel = self._resolve_path(args.get("path"), expect="file")
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolError("content deve ser string")
        if alias != "workspace":
            raise ToolError("write_file so grava no workspace (uploads e gerenciado pelo endpoint de upload)")
        encoded = content.encode("utf-8")
        max_bytes = self.limits["write_max_bytes"]
        if len(encoded) > max_bytes:
            raise ToolError(f"conteudo grande demais ({len(encoded)} bytes; limite {max_bytes})")
        shown = self._display(alias, rel)
        if path.exists() and not path.is_file():
            raise ToolError(f"destino nao e arquivo regular: {shown}")
        if not _is_within(path.parent.resolve(strict=False), self.roots[alias]):
            raise ToolError("diretorio pai fora do root")

        existing = None
        if path.exists():
            st = path.stat()
            if st.st_size > self.limits["write_backup_max_bytes"]:
                raise ToolError(
                    f"arquivo existente grande demais para backup seguro "
                    f"({st.st_size} bytes; limite {self.limits['write_backup_max_bytes']})")
            existing = {
                "bytes": st.st_size,
                "sha256": _sha256_file(path),
                "mode": oct(stat.S_IMODE(st.st_mode)),
            }
        preview = {
            "tool": "write_file",
            "path": shown,
            "bytes": len(encoded),
            "would_overwrite": existing is not None,
            "existing": existing,
            "content_head": content[: self.limits["write_preview_chars"]],
            "content_truncated": len(content) > self.limits["write_preview_chars"],
        }
        tok = self._approval_token("write_file", {"path": args.get("path"), "content": content}, existing)
        if not approved:
            verb = "sobrescrever" if existing else "criar"
            return self._approval(
                f"write_file requer aprovacao: {verb} {shown} ({len(encoded)} bytes)",
                preview, tok, text=preview["content_head"])
        if token and token != tok:
            return self._error("aprovacao expirada: arquivo/args mudaram desde o preview; gere outro preview",
                               approval_expired=True)

        backup = None
        if existing is not None:
            backup = self._backup(path, alias, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".orq-write-", dir=str(path.parent))
            tmp = Path(tmp_name)
            with os.fdopen(fd, "wb") as f:
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
            if existing is not None:
                with contextlib.suppress(OSError):
                    os.chmod(tmp, int(existing["mode"], 8))
            os.replace(tmp, path)
        finally:
            if tmp is not None and tmp.exists():
                with contextlib.suppress(OSError):
                    tmp.unlink()
        return self._result(
            f"{shown}: {len(encoded)} bytes gravados" + (" (backup feito)" if backup else ""),
            text=f"escrito {shown} ({len(encoded)} bytes)",
            path=shown, bytes=len(encoded), backup=str(backup) if backup else None,
            overwritten=existing is not None, mode=oct(stat.S_IMODE(path.stat().st_mode)),
        )

    def _backup(self, path: Path, alias: str, rel: str) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{alias}-{rel}").strip("._-") or "file"
        safe = safe[-120:]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for i in range(100):
            suffix = f"-{i}" if i else ""
            dest = self.backup_dir / f"{stamp}-{safe}{suffix}.bak"
            if not dest.exists():
                shutil.copy2(path, dest)
                return dest
        raise ToolError("nao consegui criar backup unico")

    # ---------------------------------------------------------------- run_script
    def _build_command(self, args: dict) -> tuple[list[str], str, dict, float]:
        path_arg = args.get("path")
        argv_arg = args.get("argv")
        if path_arg is not None and argv_arg is not None:
            raise ToolError("use path+args ou argv, nao ambos")
        if path_arg is None and argv_arg is None:
            raise ToolError("informe path (com args) ou argv")
        if argv_arg is not None:
            if not isinstance(argv_arg, list) or not argv_arg:
                raise ToolError("argv deve ser lista nao vazia de strings")
            if len(argv_arg) > 128:
                raise ToolError("argv tem argumentos demais")
            for item in argv_arg:
                if not isinstance(item, str) or "\x00" in item or len(item) > 4096:
                    raise ToolError("argv contem item invalido")
            alias, exe, rel = self._resolve_path(argv_arg[0], must_exist=True, expect="file")
            rest = list(argv_arg[1:])
        else:
            alias, exe, rel = self._resolve_path(path_arg, must_exist=True, expect="file")
            raw_args = args.get("args") or []
            if not isinstance(raw_args, list):
                raise ToolError("args deve ser lista de strings")
            if len(raw_args) > 128:
                raise ToolError("args tem argumentos demais")
            for item in raw_args:
                if not isinstance(item, str) or "\x00" in item or len(item) > 4096:
                    raise ToolError("args contem item invalido")
            rest = list(raw_args)
        if not os.access(exe, os.X_OK) or not (exe.stat().st_mode & 0o111):
            raise ToolError(f"script nao e executavel: {self._display(alias, rel)} (chmod +x)")
        if alias != "workspace":
            raise ToolError("run_script so executa scripts do workspace (uploads e read-only)")
        base = exe.name.lower()
        if base in SUDO_NAMES or any(x in SUDO_NAMES for x in rest[:1]):
            raise ToolError("sudo/su/pkexec nao sao permitidos")
        cwd_arg = args.get("cwd")
        if cwd_arg is not None:
            _, cwd, _ = self._resolve_path(cwd_arg, must_exist=True, expect="dir")
        else:
            cwd = self.workspace
        timeout = args.get("timeout_s")
        if timeout is None:
            timeout = self.limits["run_timeout_s"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ToolError("timeout_s deve ser numero")
        timeout = max(0.1, min(float(timeout), self.limits["run_timeout_s"]))
        cmd = [str(exe), *rest]
        return cmd, rel, {"alias": alias, "cwd": cwd, "exe": exe}, timeout

    def _run_preview(self, cmd: list[str], meta: dict) -> dict:
        exe = meta["exe"]
        st = exe.stat()
        return {
            "tool": "run_script",
            "command": cmd,
            "cwd": str(meta["cwd"]),
            "timeout_s": meta["timeout"],
            "script": self._display(meta["alias"], meta["rel"]),
            "script_bytes": st.st_size,
            "script_sha256": _sha256_file(exe),
            "env_keys": sorted(self._env().keys()),
            "note": "stdin fechado; sem shell; sem sudo; ambiente sanitizado; "
                    "aprovacao concede execucao de codigo com os privilegios do usuario",
        }

    def _tool_run_script(self, args: dict, approved: bool, token: str | None) -> dict:
        cmd, rel, meta, timeout = self._build_command(args)
        meta["rel"] = rel
        meta["timeout"] = timeout
        preview = self._run_preview(cmd, meta)
        tok = self._approval_token(
            "run_script",
            {"path": args.get("path"), "args": args.get("args"), "argv": args.get("argv"),
             "cwd": args.get("cwd"), "timeout_s": timeout},
            {"sha256": preview["script_sha256"], "cwd": str(meta["cwd"])},
        )
        if not approved:
            return self._approval(
                f"run_script requer aprovacao: {' '.join(cmd[:4])}"
                + (" ..." if len(cmd) > 4 else "") + f" (timeout {timeout:.0f}s)",
                preview, tok)
        if token and token != tok:
            return self._error("aprovacao expirada: script/args mudaram desde o preview; gere outro preview",
                               approval_expired=True)
        res = _run_bounded(
            cmd, cwd=str(meta["cwd"]), env=self._env(), timeout=timeout,
            cap_bytes=self.limits["run_output_bytes"],
        )
        max_chars = self.limits["run_text_chars"]
        out = _decode_text(res["stdout"])
        err = _decode_text(res["stderr"])
        parts = []
        if out:
            parts.append(out)
        if err:
            parts.append(("[stderr]\n" if out else "") + err)
        combined = "\n".join(parts).strip()
        text, text_truncated = _clip(combined, max_chars)
        timed_out = res["timed_out"]
        code = res["returncode"]
        ok = (not timed_out) and code == 0
        if timed_out:
            summary = f"run_script: timeout de {timeout:.0f}s; processo encerrado"
        elif code == 0:
            summary = f"run_script ok (exit 0, {res['duration_s']:.2f}s)"
        else:
            summary = f"run_script falhou (exit {code}, {res['duration_s']:.2f}s)"
        if res["stdout_truncated"] or res["stderr_truncated"]:
            summary += " · saida truncada"
        return {
            "ok": ok,
            "summary": summary,
            "text": text,
            "error": None if ok else ("timeout" if timed_out else f"exit {code}"),
            "meta": {
                "command": cmd,
                "cwd": str(meta["cwd"]),
                "exit_code": code,
                "timed_out": timed_out,
                "duration_s": round(res["duration_s"], 3),
                "stdout_bytes": res["stdout_bytes"],
                "stderr_bytes": res["stderr_bytes"],
                "stdout_truncated": res["stdout_truncated"],
                "stderr_truncated": res["stderr_truncated"],
                "text_truncated": text_truncated,
                "env_keys": sorted(self._env().keys()),
            },
        }

    # ---------------------------------------------------------------- pdf_extract
    def _tool_pdf_extract(self, args: dict, approved: bool, token: str | None) -> dict:
        alias, path, rel = self._resolve_path(args.get("path"), must_exist=True, expect="file")
        size = path.stat().st_size
        if size > self.limits["pdf_max_bytes"]:
            raise ToolError(f"PDF grande demais ({size} bytes; limite {self.limits['pdf_max_bytes']})")
        with path.open("rb") as f:
            head = f.read(1024)
        if b"%PDF-" not in head:
            raise ToolError("arquivo nao parece um PDF (magic %PDF- ausente)")
        max_pages = _clamp_int(args.get("max_pages"), self.limits["pdf_max_pages"],
                               1, 20, "max_pages")
        available = _pdf_backends()
        if not available:
            return self._error(
                "nenhum extrator de PDF disponivel: instale `pdftotext` (poppler-utils), "
                "`pypdf` ou `PyMuPDF` (nenhum download automatico foi feito)",
                available=[], missing=["pdftotext", "pypdf", "pymupdf"])
        backend = args.get("backend")
        if backend is not None:
            if backend not in ("pdftotext", "pypdf", "pymupdf"):
                raise ToolError("backend invalido")
            if backend not in available:
                raise ToolError(f"backend {backend} indisponivel; disponiveis: {available}")
            order = [backend]
        else:
            order = list(available)
        text = ""
        pages = pages_total = 0
        chosen = None
        attempts: list[str] = []
        notes: list[str] = []
        for candidate in order:
            attempts.append(candidate)
            try:
                if candidate == "pdftotext":
                    exe = shutil.which("pdftotext")
                    cmd = [exe, "-f", "1", "-l", str(max_pages), "-layout", "-enc", "UTF-8",
                           str(path), "-"]
                    res = _run_bounded(cmd, cwd=str(self.workspace), env=self._env(),
                                       timeout=self.limits["pdf_timeout_s"],
                                       cap_bytes=min(2 * 1024 * 1024,
                                                     self.limits["pdf_max_chars"] * 8))
                    text = _decode_text(res["stdout"])
                    if res["returncode"] != 0:
                        err = _decode_text(res["stderr"]).strip()[:300]
                        notes.append(f"pdftotext exit {res['returncode']}: {err}")
                        text = ""
                    else:
                        total = _pdf_pages_pdfinfo(path, env=self._env())
                        pages_total = total if total is not None else max_pages
                        pages = min(max_pages, pages_total) if total is not None else max_pages
                elif candidate == "pypdf":
                    text, pages, pages_total = _extract_pypdf(
                        path, max_pages, self.limits["pdf_max_chars"])
                else:
                    text, pages, pages_total = _extract_pymupdf(
                        path, max_pages, self.limits["pdf_max_chars"])
            except Exception as e:
                text = ""
                notes.append(f"{candidate}: {type(e).__name__}: {e}")
            if text.strip():
                chosen = candidate
                break
            if not notes:
                notes.append(f"{candidate}: sem texto extraivel")
        text, text_truncated = _clip(text, self.limits["pdf_max_chars"])
        ok = bool(text.strip())
        backend_used = chosen or order[0]
        summary = (f"{self._display(alias, rel)}: {len(text)} chars via {backend_used}, "
                   f"paginas {pages}/{pages_total or '?'}")
        if not ok:
            summary = f"PDF sem texto extraivel (tentado: {', '.join(attempts)})"
        return {
            "ok": ok,
            "summary": summary,
            "text": text,
            "error": None if ok else ("; ".join(notes) or
                                      "PDF sem texto extraivel (pode ser digitalizado; use OCR de imagem)"),
            "meta": {
                "path": self._display(alias, rel),
                "bytes": size,
                "backend": backend_used,
                "attempted_backends": attempts,
                "available_backends": available,
                "pages": pages,
                "pages_total": pages_total,
                "chars": len(text),
                "truncated": text_truncated,
                "note": "; ".join(notes) or None,
            },
        }

    # ---------------------------------------------------------------- imagem
    def image_data_uri(self, path: str, max_bytes: int | None = None,
                       convert: bool = True) -> dict:
        """Prepara uma imagem do root como `image_url` data URI (uso pela UI).

        NAO e uma tool exposta ao modelo: o data URI e grande e iria para o
        contexto. Use apenas no cliente, quando o modelo escolhido estiver em
        `vision_models`; para modelos de texto use `image_inspect`.
        """
        alias, resolved, rel = self._resolve_path(path, must_exist=True, expect="file")
        size = resolved.stat().st_size
        limit = min(self.limits["image_max_bytes"], self.limits["vision_max_bytes"])
        if max_bytes is not None:
            if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
                raise ToolError("max_bytes deve ser inteiro")
            limit = min(limit, max(1, max_bytes))
        if size > limit:
            raise ToolError(f"imagem grande demais ({size} bytes; limite {limit})")
        data = resolved.read_bytes()
        kind = _sniff_image_kind(data)
        if kind is None:
            raise ToolError("conteudo nao reconhecido como imagem (Pillow/tesseract nao serao usados)")
        converted = False
        if convert and kind not in ("png", "jpeg", "webp"):
            if importlib.util.find_spec("PIL") is None:
                raise ToolError(f"formato {kind} exige conversao para PNG, mas Pillow nao esta instalado")
            from PIL import Image
            try:
                with Image.open(io.BytesIO(data)) as im:
                    if im.mode not in ("RGB", "RGBA"):
                        im = im.convert("RGBA" if "A" in im.mode else "RGB")
                    out = io.BytesIO()
                    im.save(out, format="PNG")
                    data = out.getvalue()
            except Exception as e:
                raise ToolError(f"nao consegui converter a imagem para PNG: {e}") from None
            kind, converted = "png", True
        if len(data) > min(self.limits["image_max_bytes"], self.limits["vision_max_bytes"]):
            raise ToolError("imagem convertida grande demais para data URI")
        mime = _IMAGE_MIME[kind]
        uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        shown = self._display(alias, rel)
        return {
            "ok": True,
            "summary": f"{shown}: {kind} {len(data)} bytes para image_url",
            "text": "",
            "data_uri": uri,
            "meta": {
                "path": shown,
                "mime": mime,
                "kind": kind,
                "bytes": len(data),
                "source_bytes": size,
                "converted_to_png": converted,
                "vision_models": list(self.vision_models),
                "note": "envie como {'type':'image_url','image_url':{'url': data_uri}}; "
                        "nao coloque o data URI no resultado de uma tool",
            },
        }

    def pdf_pages_data_uris(self, path: str, max_pages: int | None = None,
                            dpi: int | None = None) -> dict:
        """Rasteriza paginas de um PDF como data URIs para `image_url` (UI).

        E o caminho para PDF escaneado em modelo com vision; nao e tool e nao
        deve voltar ao contexto. Para modelos de texto, use `pdf_extract` e/ou
        OCR. Requer PyMuPDF ou `pdftoppm` (poppler); nada e instalado aqui.
        """
        alias, resolved, rel = self._resolve_path(path, must_exist=True, expect="file")
        size = resolved.stat().st_size
        if size > self.limits["pdf_max_bytes"]:
            raise ToolError(f"PDF grande demais ({size} bytes; limite {self.limits['pdf_max_bytes']})")
        with resolved.open("rb") as f:
            if b"%PDF-" not in f.read(1024):
                raise ToolError("arquivo nao parece um PDF (magic %PDF- ausente)")
        max_pages = _clamp_int(max_pages, min(5, self.limits["pdf_max_pages"]),
                               1, self.limits["pdf_max_pages"], "max_pages")
        dpi = _clamp_int(dpi, self.limits["pdf_vision_dpi"], 72, 200, "dpi")
        per_page_cap = self.limits["vision_max_bytes"]
        total_cap = self.limits["pdf_vision_max_bytes"]
        pages: list[dict] = []
        backend = None
        pages_total = None
        truncated = False
        total_bytes = 0

        def add_page(number: int, data: bytes) -> bool:
            nonlocal total_bytes, truncated
            if len(data) > per_page_cap:
                raise ToolError(
                    f"pagina {number} renderizada grande demais ({len(data)} bytes; "
                    f"limite {per_page_cap}); reduza o dpi")
            if total_bytes + len(data) > total_cap:
                truncated = True
                return False
            pages.append({
                "page": number,
                "mime": "image/png",
                "bytes": len(data),
                "data_uri": "data:image/png;base64," + base64.b64encode(data).decode("ascii"),
            })
            total_bytes += len(data)
            return True

        fitz = _load_pymupdf()
        if fitz is not None:
            backend = "pymupdf"
            doc = fitz.open(str(resolved))
            try:
                pages_total = doc.page_count
                for i in range(min(max_pages, pages_total)):
                    pix = doc.load_page(i).get_pixmap(
                        matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
                    if not add_page(i + 1, pix.tobytes("png")):
                        break
            finally:
                doc.close()
        else:
            exe = shutil.which("pdftoppm")
            if not exe:
                return self._error(
                    "PDF para imagem indisponivel: instale PyMuPDF ou `pdftoppm` "
                    "(poppler-utils); nada foi instalado automaticamente",
                    available=[], missing=["pymupdf", "pdftoppm"])
            backend = "pdftoppm"
            tmpdir = Path(tempfile.mkdtemp(prefix="orq-pdf-", dir=str(self._tmp)))
            try:
                prefix = tmpdir / "page"
                res = _run_bounded(
                    [exe, "-f", "1", "-l", str(max_pages), "-png", "-r", str(dpi),
                     str(resolved), str(prefix)],
                    cwd=str(self.workspace), env=self._env(),
                    timeout=self.limits["pdf_timeout_s"],
                    cap_bytes=self.limits["run_output_bytes"])
                if res["returncode"] != 0:
                    raise ToolError(
                        f"pdftoppm falhou (exit {res['returncode']}): "
                        f"{_decode_text(res['stderr']).strip()[:300]}")
                files = sorted(
                    tmpdir.glob("page*.png"),
                    key=lambda p: int(re.search(r"(\d+)$", p.stem).group(1))
                    if re.search(r"(\d+)$", p.stem) else 0)
                total = _pdf_pages_pdfinfo(resolved, env=self._env())
                pages_total = total if total is not None else len(files)
                for i, f in enumerate(files[:max_pages]):
                    if not add_page(i + 1, f.read_bytes()):
                        break
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
        if not pages:
            return self._error("nao consegui rasterizar nenhuma pagina do PDF",
                               backend=backend, pages_total=pages_total)
        shown = self._display(alias, rel)
        return {
            "ok": True,
            "summary": f"{shown}: {len(pages)} pagina(s) em data URI via {backend} "
                       f"({dpi} dpi, {total_bytes} bytes)",
            "text": "",
            "pages": pages,
            "meta": {
                "path": shown,
                "backend": backend,
                "dpi": dpi,
                "pages_returned": len(pages),
                "pages_total": pages_total,
                "bytes": total_bytes,
                "truncated": truncated,
                "vision_models": list(self.vision_models),
                "note": "envie cada data_uri como image_url; nao coloque no contexto de tool",
            },
        }

    def _tool_image_inspect(self, args: dict, approved: bool, token: str | None) -> dict:
        alias, path, rel = self._resolve_path(args.get("path"), must_exist=True, expect="file")
        size = path.stat().st_size
        if size > self.limits["image_max_bytes"]:
            raise ToolError(f"imagem grande demais ({size} bytes; limite {self.limits['image_max_bytes']})")
        shown = self._display(alias, rel)
        if importlib.util.find_spec("PIL") is None:
            return self._error("Pillow nao instalado; metadados de imagem indisponiveis (nada foi instalado)",
                               path=shown, pillow=False)
        from PIL import Image, ExifTags, UnidentifiedImageError

        width = height = None
        fmt = mode = None
        exif: dict = {}
        info: dict = {}
        try:
            with Image.open(path) as im:
                fmt, (width, height), mode = im.format, im.size, im.mode
                info = _json_safe(dict(im.info))
                with contextlib.suppress(Exception):
                    raw_exif = im.getexif()
                    for tag_id, value in list(raw_exif.items())[:60]:
                        name = ExifTags.TAGS.get(tag_id, str(tag_id))
                        exif[str(name)] = _json_safe(value)
        except (UnidentifiedImageError, OSError) as e:
            return self._error(f"nao consegui abrir a imagem: {e}", path=shown, bytes=size)

        want_ocr = args.get("ocr")
        if want_ocr is None:
            want_ocr = True
        elif not isinstance(want_ocr, bool):
            raise ToolError("ocr deve ser booleano")
        tesseract = shutil.which("tesseract")
        ocr_meta = {"available": bool(tesseract), "used": False, "chars": 0,
                    "truncated": False, "error": None}
        ocr_text = ""
        if want_ocr and tesseract:
            res = _run_bounded(
                [tesseract, str(path), "stdout", "--psm", "3"], cwd=str(self.workspace),
                env=self._env(), timeout=self.limits["image_ocr_timeout_s"],
                cap_bytes=min(self.limits["run_output_bytes"], self.limits["image_max_ocr_chars"] * 4),
            )
            ocr_meta["used"] = True
            if res["returncode"] == 0:
                ocr_text = _decode_text(res["stdout"]).strip()
                ocr_meta["truncated"] = res["stdout_truncated"]
            else:
                ocr_meta["error"] = _decode_text(res["stderr"]).strip()[:300] or f"exit {res['returncode']}"
        ocr_text, text_truncated = _clip(ocr_text, self.limits["image_max_ocr_chars"])
        ocr_meta["chars"] = len(ocr_text)
        ocr_meta["text_truncated"] = text_truncated
        summary = f"{shown}: {fmt or '?'} {width}x{height} {mode or ''}".rstrip()
        if tesseract and want_ocr:
            summary += f" · OCR {ocr_meta['chars']} chars" if not ocr_meta["error"] else " · OCR falhou"
        elif not tesseract:
            summary += " · tesseract ausente (sem OCR)"
        return {
            "ok": True,
            "summary": summary,
            "text": ocr_text,
            "meta": {
                "path": shown,
                "bytes": size,
                "format": fmt,
                "width": width,
                "height": height,
                "mode": mode,
                "exif": exif,
                "info": info,
                "ocr": ocr_meta,
                "tool_uses_vision": False,
                "vision_models": list(self.vision_models),
                "note": "image_inspect nao usa VLM: entrega metadados/EXIF + OCR. "
                        "Se o modelo atual tem vision "
                        f"({', '.join(self.vision_models) or 'nenhum configurado'}), anexe a imagem como "
                        "image_url data URI; use esta tool como fallback em modelos de texto.",
            },
        }


# --------------------------------------------------------------------------- dependencias
def _load_pymupdf():
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        pass
    try:
        import fitz
        return fitz
    except ImportError:
        return None


def _pdf_backends() -> list[str]:
    out = []
    if shutil.which("pdftotext"):
        out.append("pdftotext")
    if importlib.util.find_spec("pypdf") is not None:
        out.append("pypdf")
    if importlib.util.find_spec("pymupdf") is not None or importlib.util.find_spec("fitz") is not None:
        out.append("pymupdf")
    return out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _pdf_pages_pdfinfo(path: Path, env: dict | None = None) -> int | None:
    exe = shutil.which("pdfinfo")
    if not exe:
        return None
    with contextlib.suppress(Exception):
        r = subprocess.run([exe, str(path)], capture_output=True, text=True, timeout=10, env=env)
        if r.returncode == 0:
            m = re.search(r"^Pages:\s+(\d+)", r.stdout, re.M)
            if m:
                return int(m.group(1))
    return None


def _extract_pypdf(path: Path, max_pages: int, max_chars: int) -> tuple[str, int, int]:
    from pypdf import PdfReader
    reader = PdfReader(str(path))
    total = len(reader.pages)
    if getattr(reader, "is_encrypted", False):
        with contextlib.suppress(Exception):
            reader.decrypt("")
    parts = []
    chars = 0
    pages = 0
    for i in range(min(max_pages, total)):
        try:
            page_text = reader.pages[i].extract_text() or ""
        except Exception as e:
            page_text = f"[pagina {i + 1}: erro {type(e).__name__}: {e}]"
        parts.append(f"--- pagina {i + 1} ---\n{page_text}")
        pages += 1
        chars += len(page_text)
        if chars >= max_chars:
            break
    return "\n".join(parts), pages, total


def _extract_pymupdf(path: Path, max_pages: int, max_chars: int) -> tuple[str, int, int]:
    fitz = _load_pymupdf()
    if fitz is None:
        raise RuntimeError("PyMuPDF nao instalado")
    doc = fitz.open(str(path))
    try:
        total = doc.page_count
        parts = []
        chars = 0
        pages = 0
        for i in range(min(max_pages, total)):
            try:
                page_text = doc.load_page(i).get_text("text") or ""
            except Exception as e:
                page_text = f"[pagina {i + 1}: erro {type(e).__name__}: {e}]"
            parts.append(f"--- pagina {i + 1} ---\n{page_text}")
            pages += 1
            chars += len(page_text)
            if chars >= max_chars:
                break
        return "\n".join(parts), pages, total
    finally:
        doc.close()


def _run_bounded(cmd: list[str], *, cwd: str, env: dict, timeout: float, cap_bytes: int) -> dict:
    """Executa sem shell, com stdin fechado, e guarda no maximo `cap_bytes` por stream."""
    t0 = time.monotonic()
    cap_bytes = max(1, int(cap_bytes))
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as e:
        return {
            "stdout": b"", "stderr": str(e).encode(), "returncode": -1, "timed_out": False,
            "duration_s": time.monotonic() - t0, "stdout_bytes": 0, "stderr_bytes": 0,
            "stdout_truncated": False, "stderr_truncated": False,
        }

    stores = {
        "stdout": {"buf": bytearray(), "total": 0, "truncated": False},
        "stderr": {"buf": bytearray(), "total": 0, "truncated": False},
    }

    def pump(pipe, store):
        try:
            while True:
                chunk = pipe.read(8192)
                if not chunk:
                    break
                store["total"] += len(chunk)
                room = cap_bytes - len(store["buf"])
                if room > 0:
                    store["buf"] += chunk[:room]
                    if len(chunk) > room:
                        store["truncated"] = True
                else:
                    store["truncated"] = True
        except (ValueError, OSError):
            pass

    threads = [
        threading.Thread(target=pump, args=(proc.stdout, stores["stdout"]), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, stores["stderr"]), daemon=True),
    ]
    for t in threads:
        t.start()

    timed_out = False
    code = None
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            code = proc.wait(timeout=5)
        if code is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                code = proc.wait(timeout=5)
    finally:
        # o processo principal ja saiu (ou foi morto): nao deixa filhos/daemons
        # segurando os pipes nem sobrevivendo ao request.
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        for t in threads:
            t.join(5)
        for pipe in (proc.stdout, proc.stderr):
            with contextlib.suppress(OSError, ValueError):
                pipe.close()
    return {
        "stdout": bytes(stores["stdout"]["buf"]),
        "stderr": bytes(stores["stderr"]["buf"]),
        "returncode": code if code is not None else -1,
        "timed_out": timed_out,
        "duration_s": time.monotonic() - t0,
        "stdout_bytes": stores["stdout"]["total"],
        "stderr_bytes": stores["stderr"]["total"],
        "stdout_truncated": stores["stdout"]["truncated"],
        "stderr_truncated": stores["stderr"]["truncated"],
    }
