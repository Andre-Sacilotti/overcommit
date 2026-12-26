"""Prompts autocontidos para os consultores externos (somente leitura)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

MAX_FILE_BYTES = 40_000


def _within(path: Path, cwd: Path) -> bool:
    try:
        path.resolve().relative_to(cwd.resolve())
        return True
    except (ValueError, OSError):
        return False


def read_context(cwd: str, files: list[str] | None, max_bytes: int = 120_000) -> tuple[str, list[str]]:
    """Le arquivos de contexto dentro de `cwd`; devolve (texto, avisos)."""
    root = Path(cwd).expanduser().resolve()
    chunks, warnings, total = [], [], 0
    for name in files or []:
        p = Path(name).expanduser()
        p = p if p.is_absolute() else root / p
        if not _within(p, root):
            warnings.append(f"ignorado (fora do cwd): {name}")
            continue
        try:
            if not p.is_file():
                warnings.append(f"ignorado (nao e arquivo): {name}")
                continue
            data = p.read_bytes()[:MAX_FILE_BYTES]
            text = data.decode("utf-8", "replace")
        except OSError as e:
            warnings.append(f"ignorado ({e}): {name}")
            continue
        if b"\x00" in data:
            warnings.append(f"ignorado (binario): {name}")
            continue
        if total + len(text) > max_bytes:
            left = max(0, max_bytes - total)
            if left <= 0:
                warnings.append(f"ignorado (limite de contexto): {name}")
                continue
            text = text[:left]
            warnings.append(f"truncado no limite: {name}")
        total += len(text)
        rel = p.relative_to(root) if _within(p, root) else p
        chunks.append(f"### {rel}\n```\n{text}\n```")
    return "\n\n".join(chunks), warnings


def git_diff(cwd: str, max_bytes: int = 120_000) -> tuple[str, list[str]]:
    """Diff da arvore de trabalho (staged + unstaged) e lista de arquivos alterados."""
    try:
        st = subprocess.run(["git", "status", "--short"], cwd=cwd, capture_output=True,
                            text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return "", []
    if st.returncode != 0:
        return "", []
    files = [line.strip() for line in st.stdout.splitlines() if line.strip()]
    diff = ""
    for args in (["git", "diff", "HEAD", "--"], ["git", "diff", "--"]):
        try:
            r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout.strip():
            diff = r.stdout
            break
    if len(diff) > max_bytes:
        diff = diff[:max_bytes] + "\n\n[diff truncado]\n"
    return diff, files


def _context_block(cwd: str, context_files: list[str] | None, max_bytes: int) -> str:
    text, warnings = read_context(cwd, context_files, max_bytes)
    parts = []
    if warnings:
        parts.append("Avisos de contexto:\n- " + "\n- ".join(warnings))
    if text:
        parts.append("Arquivos de contexto:\n\n" + text)
    return "\n\n".join(parts)


COMMON_RULES = """\
Regras:
- Voce e um consultor SOMENTE LEITURA. Nao edite, crie ou remova arquivos; nao rode comandos.
- Use as ferramentas de leitura apenas para conferir o alvo/contexto e dependencias diretas;
  nao faca uma auditoria do repositorio inteiro.
- Nao invente caminhos: cite `path:line` quando afirmar algo sobre o codigo.
- Se faltar contexto para responder, diga exatamente o que falta.
- Responda em portugues, de forma direta e estruturada.
"""


def planner_prompt(task: str, cwd: str, context_files: list[str] | None = None,
                   max_context_bytes: int = 120_000) -> str:
    ctx = _context_block(cwd, context_files, max_context_bytes)
    return f"""\
Voce e um consultor de planejamento de engenharia de software.

Contexto de execucao: o projeto roda em uma unica GPU local, com um modelo carregado
por vez; trocar de modelo custa de 14 a 65 segundos. O orquestrador (omp) delega
subagentes locais e tambem pode consultar voce. Priorize planos que reduzam idas e
vindas e que sejam verificaveis.

Projeto: `{cwd}`
Pedido:
{task}

{ctx}

{COMMON_RULES}

Diretriz de foco: se os arquivos de contexto acima ja cobrem o pedido, NAO explore o
repositorio inteiro; leia apenas o que faltar e responda. Uma exploracao longa custa
minutos de GPU/tokens e nao melhora o plano.

Entregue um plano com:
1. Objetivo e criterio de sucesso.
2. Premissas e o que voce verificou no repositorio.
3. Passos ordenados, com arquivos provaveis e comandos de verificacao.
4. Riscos e pontos de atencao (bordas, concorrencia, seguranca, regressao).
5. O que NAO fazer / o que deixar para depois.
"""


def review_prompt(target: str, focus: str, cwd: str, max_bytes: int = 120_000) -> str:
    diff, files = git_diff(cwd, max_bytes)
    if target.strip().lower() in ("", "diff", "changes", "working-tree"):
        alvo = "a mudanca atual na arvore de trabalho"
        if diff:
            alvo += f"\n\nArquivos alterados:\n" + "\n".join(f"- {f}" for f in files)
            alvo += f"\n\n```diff\n{diff}\n```"
        else:
            alvo += "\n\n(nenhum diff encontrado; revise pelo que estiver descrito abaixo)"
        if not diff and not files:
            alvo += ("\n\nATENCAO: o cwd nao e um repositorio git ou nao tem diff. "
                     "Se o pedido nao descrever a mudanca, responda que falta um alvo explicito.")
    else:
        p = Path(target).expanduser()
        p = p if p.is_absolute() else Path(cwd) / p
        if p.is_file() and _within(p, Path(cwd)):
            text = p.read_text(encoding="utf-8", errors="replace")[:max_bytes]
            alvo = f"o arquivo `{p}`:\n\n```\n{text}\n```"
        else:
            alvo = target
    focus_line = f"\nFoco adicional: {focus}\n" if focus else ""
    return f"""\
Voce e um revisor adversarial de codigo. Seu trabalho e achar o que esta errado,
nao elogiar.

Projeto: `{cwd}`
Alvo da revisao: {alvo}
{focus_line}
Escopo: revise apenas o alvo acima e as dependencias diretas citadas nele. Nao faca uma
auditoria do repositorio inteiro; se precisar ler outro arquivo, leia o minimo e volte.

{COMMON_RULES}

Ataque, no minimo: premissas falsas, bugs de logica, condicoes de borda, concorrencia,
tratamento de erro, seguranca (entrada nao confiavel, path traversal, segredos),
regressões em relacao ao comportamento existente e testes que faltam.

Formato da resposta:
- Achados numerados, cada um com: severidade (bloqueante | alto | medio | baixo),
  evidencia `path:line`, explicacao do problema, como reproduzir e correcao sugerida.
- Depois, um veredito: APROVAR | APROVAR COM RESSALVAS | REJEITAR.
- Se nao houver achados relevantes, diga isso e liste o que foi verificado.
"""


def followup_prompt(message: str) -> str:
    return f"""\
Continuacao da consulta anterior. Mantenha o papel e as regras de somente leitura.
Pedido adicional:
{message}
"""


def local_instruction(task: str, cwd: str) -> str:
    return f"""\
O consultor local (modelo `planner` no agendador) foi escolhido, mas a ponte MCP nao
executa agentes do omp. Use a ferramenta `task` com `agent: planner` e o brief abaixo:

Projeto: {cwd}
Tarefa:
{task}

Peca o mesmo formato de plano: objetivo, premissas, passos ordenados com arquivos e
verificacao, riscos e o que nao fazer.
"""
