"""Hook do Claude Code para Write/Edit/MultiEdit em arquivos Python e TS/JS.

Economia de tokens: o hook não imprime nada quando não há duplicata e, quando
há, devolve no máximo ``limit`` linhas curtas.

- ``PreToolUse``: bloqueia só com evidência forte (``exact``/``struct``), com o
  motivo em poucas linhas para o agente reutilizar a função existente.
- ``PostToolUse``: avisa (sem bloquear) sobre ``formula`` e ``near``.

- ``PostToolUse`` de ``Bash``/``PowerShell``: o comando pode ter escrito código (``sed``, script). Compara os
  arquivos com o que o índice guardava e avisa, inclusive ``exact``/``struct`` (já não dá para bloquear).

``CPCHECK_MODE=warn`` desliga o bloqueio (tudo vira aviso no PostToolUse).
Uma ``def`` com ``# cpcheck: ignore`` na mesma linha ou na anterior é ignorada.
"""

from __future__ import annotations

import json
from datetime import datetime
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

from .config import SOURCE_EXT, is_test_name, is_test_path
from .extract import FunctionInfo, extract_functions
from .index import Index, Match, find_root

STRONG = {"exact", "struct"}
PROVEN = ("cópia provada (o corpo é o mesmo, conferido por hash): não é falso positivo. Reutilize a existente; se a "
          "cópia ficar, registre como cópia mantida e o motivo")
IGNORE_MARK = "cpcheck: ignore"

TEST_HINT = ("Em teste: fixture/helper igual vai para o conftest.py (em TS, um módulo de helpers); teste igual, apague; mesma forma com outros "
             "valores, junte com parametrize.")


def _apply_edits(text: str, edits: list[dict], reverse: bool = False) -> str:
    for e in reversed(edits) if reverse else edits:
        old, new = e.get("old_string", ""), e.get("new_string", "")
        if reverse:
            old, new = new, old
        if not old:
            continue
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def _before_after(event: str, tool: str, inp: dict, path: Path, response=None) -> tuple[str, str] | None:
    disk = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    # o Claude Code manda o conteúdo anterior no PostToolUse (None = arquivo novo): sem isso, reescrever um
    # arquivo com Write tratava todas as funções como novas e repetia os avisos
    if event == "PostToolUse" and isinstance(response, dict) and "originalFile" in response:
        if response["originalFile"] is not None:
            return response["originalFile"], disk
        # null em Edit = arquivo grande (medido: acima de ~11 kB), não arquivo novo: desfaz a edição mais abaixo.
        # Tratar como vazio cobrava o arquivo inteiro a cada edição (55 funções no lugar de 1)
    edits = inp.get("edits") if tool == "MultiEdit" else [inp] if tool == "Edit" else None
    if tool == "Write":
        content = inp.get("content", "")
        return (disk, content) if event == "PreToolUse" else ("", disk)
    if edits is None:
        return None
    if event == "PreToolUse":
        return disk, _apply_edits(disk, edits)
    return _apply_edits(disk, edits, reverse=True), disk


def _ignored(source_lines: list[str], f: FunctionInfo) -> bool:
    for ln in (f.lineno - 1, f.lineno - 2):
        if 0 <= ln < len(source_lines) and IGNORE_MARK in source_lines[ln]:
            return True
    return False


def _noise(f: FunctionInfo, m: Match) -> bool:
    """Testes vizinhos têm o mesmo esqueleto (118 de 2.481 num repositório real, casos diferentes): "parecido"
    entre dois testes fica para o review julgar."""
    return m.kind == "near" and is_test_name(f.qualname) and is_test_name(m.qualname)


def new_or_changed(before: str, after: str, rel: str, min_tokens: int, formulas: bool = True) -> list[FunctionInfo]:
    old = {(f.qualname, f.h_struct) for f in extract_functions(before, rel, min_tokens, formulas)}
    lines = after.splitlines()
    return [
        f for f in extract_functions(after, rel, min_tokens, formulas)
        if (f.qualname, f.h_struct) not in old and not _ignored(lines, f)
    ]


def check_change(event: str, tool: str, inp: dict, mode: str, limit: int = 3,
                 response=None, stats: dict | None = None) -> tuple[str, list[str]] | None:
    """Devolve (nível, linhas) — nível é ``block`` ou ``warn`` — ou None."""
    file_path = inp.get("file_path", "")
    if not file_path.endswith(SOURCE_EXT):
        return None
    path = Path(file_path)
    pair = _before_after(event, tool, inp, path, response)
    if pair is None:
        return None
    root = find_root(path.parent.resolve())
    idx = Index(root)
    try:
        try:
            idx.scan()
        except sqlite3.OperationalError:  # outro hook gravando no índice: consulta o que já existe
            idx.db.rollback()
        rel = idx.rel(path)
        funcs = new_or_changed(pair[0], pair[1], rel, idx.min_tokens, idx.config.formula)
        # no PreToolUse o índice ainda tem a versão antiga do arquivo: função que a edição renomeia ou
        # apaga não é "existente" (senão renomear bloqueava contra si mesma)
        stays = {f.qualname for f in extract_functions(pair[1], rel, 1, False)}
        hits: list[tuple[FunctionInfo, Match]] = []
        for f in funcs:
            hits.extend((f, m) for m in idx.query(f, limit=limit)
                        if (m.path != rel or m.qualname in stays - {f.qualname}) and not _noise(f, m))
    finally:
        idx.close()
    if stats is not None:  # alimenta o hook.log: o que foi checado, mesmo quando nada foi achado
        stats.update(root=root, arquivo=rel, checadas=len(funcs), achados=sorted({m.kind for _, m in hits}))

    strong = [(f, m) for f, m in hits if m.kind in STRONG]
    weak = [(f, m) for f, m in hits if m.kind not in STRONG]
    if event == "PreToolUse":
        chosen, level = (strong, "block") if mode == "block" else ([], "")
    else:
        chosen, level = (weak if mode == "block" else hits), "warn"
    if not chosen:
        return None
    return level, _lines(chosen, limit)


def _lines(chosen: list[tuple[FunctionInfo, Match]], limit: int) -> list[str]:
    """Uma linha por função nova: a melhor correspondência por extenso, as demais só como caminho."""
    grouped: dict[str, list[Match]] = {}
    for f, m in chosen:
        grouped.setdefault(f.qualname, []).append(m)
    lines = []
    for qual, ms in list(grouped.items())[:limit]:
        best = ms[0]
        extra = f"; também em {', '.join(f'{m.path}:{m.lineno}' for m in ms[1:])}" if len(ms) > 1 else ""
        lines.append(f"`{qual}` (nova) ≈ `{best.qualname}` em {best.path}:{best.lineno} [{best.kind}]{extra}")
    if len(grouped) > limit:  # o aviso não se repete: cortar calado perderia o resto
        lines.append(f"e mais {len(grouped) - limit} funções: rode `cpcheck diff --base origin/main` para ver todas")
    return lines


SHELL_TOOLS = ("Bash", "PowerShell")
# código que chega por estes comandos não foi escrito agora: só atualiza a base de comparação
GIT_MOVES = re.compile(r"\bgit\b[^|;&\n]*\b(checkout|switch|pull|merge|rebase|reset|stash|cherry-pick|revert|worktree"
                       r"|restore|am|clone)\b")
# cd/pushd/Set-Location/git -C <pasta>, ou um arquivo de código citado
PLACES = re.compile(r"(?:\b(cd|pushd|Set-Location)|-C)\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)"
                    r"|([^\s\"';&|=()]+\.(?:py|[cm]?[jt]sx?))\b")
RECENT = 600  # segundos: teto de um comando; arquivo mais velho que isso foi mexido fora da sessão
MAX_FILES = 20  # mais que isso é gerador, formatador ou cópia de pasta, não função escrita agora


def _roots(command: str, cwd: Path) -> list[Path]:
    """Checkouts que o comando pode ter mexido: o da sessão e os citados (``cd .worktrees/x && …``)."""
    here, found = cwd, [cwd]
    for m in PLACES.finditer(command):
        text = re.sub(r"^/([a-zA-Z])/", r"\1:/", (m[2] or m[3]).strip("\"'"))  # /c/Users do Git Bash
        try:
            place = here / Path(text).expanduser()
            if not place.exists():
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        if m[1]:
            here = place
        found.append(place if place.is_dir() else place.parent)
    roots = dict.fromkeys(find_root(p.resolve()) for p in found)
    return [r for r in roots if (r / ".git").exists() or (r / ".cpcheck").exists()][:3]


def _written(root: Path, report: bool, limit: int) -> tuple[list[tuple[FunctionInfo, Match]], dict]:
    """(achados, números para o log) do que mudou em ``root`` desde a última vez que o índice olhou."""
    idx = Index(root)
    try:
        files = dict(idx.db.execute("SELECT path, sha FROM files"))
        funcs = set(idx.db.execute("SELECT path, qualname, h_struct FROM functions"))
        try:
            idx.scan()
        except sqlite3.OperationalError:  # outro hook gravando: ele mesmo está olhando a mudança
            idx.db.rollback()
            return [], {}
        now = time.time()
        changed = [p for p, sha in idx.db.execute("SELECT path, sha FROM files") if files.get(p) != sha
                   and now - (root / p).stat().st_mtime < RECENT]
        if not files or not changed or not report or len(changed) > MAX_FILES:  # sem base ainda, ou nada a cobrar
            return [], {}
        hits, checked = [], 0
        for rel in changed:
            source = (root / rel).read_text(encoding="utf-8", errors="replace")
            lines = source.splitlines()
            for f in extract_functions(source, rel, idx.min_tokens, idx.config.formula):
                if (rel, f.qualname, f.h_struct) in funcs or _ignored(lines, f):
                    continue
                checked += 1
                hits.extend((f, m) for m in idx.query(f, limit=limit) if not _noise(f, m))
    finally:
        idx.close()
    return hits, {"root": root, "arquivo": ", ".join(changed), "checadas": checked,
                  "achados": sorted({m.kind for _, m in hits})}


def check_shell(command: str, cwd: Path, limit: int = 3) -> list[tuple[list[str], dict]]:
    """Um par (linhas do aviso, números para o log) por checkout em que o comando escreveu código."""
    report = not GIT_MOVES.search(command)
    out = []
    for root in _roots(command, cwd):
        hits, stats = _written(root, report, limit)
        if stats:
            out.append((_lines(hits, limit), stats))
    return out


def _log(stats: dict, event: str, mode: str, level: str) -> None:
    """Uma linha JSON por execução em ``.cpcheck/hook.log``: sem isso não dá para saber se o hook
    rodou e não achou nada ou se nem olhou (``checadas`` = 0: função pequena ou nada novo)."""
    if "root" not in stats:
        return
    rec = {"t": datetime.now().isoformat(timespec="seconds"), "evento": event, "modo": mode,
           "arquivo": stats["arquivo"], "checadas": stats["checadas"], "achados": stats["achados"], "nivel": level}
    try:
        with open(Path(stats["root"]) / ".cpcheck" / "hook.log", "a", encoding="utf-8") as f:
            print(json.dumps(rec, ensure_ascii=False), file=f)
    except OSError:  # log nunca pode travar o agente
        pass


def _warning(lines: list[str], in_test: bool) -> dict:
    ctx = "cpcheck: possível duplicata (avalie reutilizar a existente):\n" + "\n".join(f"- {line}" for line in lines)
    if any(f"[{k}]" in line for line in lines for k in STRONG):
        ctx += f"\n[exact]/[struct] = {PROVEN}."
    if in_test:
        ctx += f"\n{TEST_HINT}"
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": ctx}}


def _run_shell(payload: dict, mode: str) -> int:
    command = (payload.get("tool_input") or {}).get("command") or ""
    try:
        results = check_shell(command, Path(payload.get("cwd") or os.getcwd()))
    except Exception as exc:  # o hook nunca pode travar o agente
        print(f"cpcheck: erro ignorado ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 0
    lines: list[str] = []
    in_test = False
    for found, stats in results:
        _log(stats, "PostToolUse:terminal", mode, "warn" if found else "")
        lines += found
        in_test |= bool(found) and any(is_test_path(p) for p in stats["arquivo"].split(", "))
    if lines:
        print(json.dumps(_warning(lines, in_test), ensure_ascii=False))
    return 0


def run(stream=sys.stdin) -> int:
    try:
        payload = json.load(stream)
    except json.JSONDecodeError:
        return 0
    event = payload.get("hook_event_name", "PreToolUse")
    tool = payload.get("tool_name", "")
    mode = os.environ.get("CPCHECK_MODE", "block")
    if tool in SHELL_TOOLS and event == "PostToolUse":
        return _run_shell(payload, mode)
    if tool not in ("Write", "Edit", "MultiEdit"):
        return 0
    stats: dict = {}
    try:
        result = check_change(event, tool, payload.get("tool_input") or {}, mode,
                              response=payload.get("tool_response"), stats=stats)
    except Exception as exc:  # o hook nunca pode travar o agente
        print(f"cpcheck: erro ignorado ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 0
    _log(stats, event, mode, result[0] if result else "")
    if result is None:
        return 0
    level, lines = result
    body = "\n".join(f"- {line}" for line in lines)
    if level == "block":
        reason = (
            f"cpcheck: já existe função equivalente no repo:\n{body}\n"
            "Importe e use a existente em vez de recriar. Se está movendo a função, apague a original antes. "
            "Se a cópia for intencional, marque a def com `# cpcheck: ignore`."
        )
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}
    else:
        out = _warning(lines, is_test_path(stats["arquivo"]))
    print(json.dumps(out, ensure_ascii=False))
    return 0
