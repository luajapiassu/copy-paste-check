"""Arquivo editado pelo terminal (sed, script): o hook compara com o que o índice guardava antes."""
import contextlib
import io
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from copy_paste_check import hook
from copy_paste_check.index import Index

BASE = '''
def media_ponderada(valores, pesos):
    total = 0
    soma_pesos = 0
    for valor, peso in zip(valores, pesos):
        total += valor * peso
        soma_pesos += peso
    if soma_pesos == 0:
        return None
    return total / soma_pesos
'''
COPIA = BASE.replace("media_ponderada", "wavg").replace("valores", "xs")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / ".git").mkdir(parents=True)
    (r / "calc.py").write_text(BASE)
    (r / "velho.py").write_text("X = 1\n")
    idx = Index(r)
    idx.scan()
    idx.close()
    return r


def shell(repo: Path, command: str = "python gera.py", tool: str = "Bash", event: str = "PostToolUse", cwd=None) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook.run(io.StringIO(json.dumps({"hook_event_name": event, "tool_name": tool, "cwd": str(cwd or repo),
                                         "tool_input": {"command": command}})))
    return buf.getvalue()


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("alvo", ["novo.py", "velho.py"])
def test_avisa_copia_escrita_pelo_terminal(repo: Path, tool, alvo):
    """Avisa também em modo block: depois do comando não dá para impedir, e o PreToolUse não viu nada."""
    (repo / alvo).write_text(COPIA)
    out = shell(repo, tool=tool)
    assert "wavg" in out and "calc.py:2" in out and "[struct]" in out and "PostToolUse" in out
    assert shell(repo) == ""  # não repete no comando seguinte


def test_so_cobra_a_funcao_nova_do_arquivo(repo: Path):
    (repo / "velho.py").write_text(COPIA)
    shell(repo)
    (repo / "velho.py").write_text(COPIA + "\n\ndef outra(a):\n    return a\n")
    assert shell(repo) == ""


def test_comando_que_nao_mexe_em_codigo_fica_calado(repo: Path):
    assert shell(repo, "ls -la") == ""


@pytest.mark.parametrize("cmd", ["git pull", "git -C x checkout main", "cd y && git merge origin/main", "git stash pop"])
def test_codigo_que_veio_do_git_nao_e_cobrado(repo: Path, cmd):
    (repo / "novo.py").write_text(COPIA)
    assert shell(repo, cmd) == ""
    assert shell(repo, "ls") == ""  # e vira a base do próximo


def test_arquivo_mexido_fora_da_sessao_nao_e_cobrado(repo: Path):
    (repo / "novo.py").write_text(COPIA)
    antigo = time.time() - 3600
    os.utime(repo / "novo.py", (antigo, antigo))
    assert shell(repo) == ""


def test_primeiro_uso_so_cria_a_base(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "a.py").write_text(BASE + COPIA)
    assert shell(tmp_path) == ""


def test_acha_a_worktree_citada_no_comando(repo: Path, tmp_path: Path):
    """A sessão fica no checkout principal e o comando faz ``cd`` para a worktree."""
    (repo / "wt" / ".git").mkdir(parents=True)
    (repo / "wt" / "calc.py").write_text(BASE)
    idx = Index(repo / "wt")
    idx.scan()
    idx.close()
    (repo / "wt" / "novo.py").write_text(COPIA)
    out = shell(repo, 'cd "wt" && sed -i s/a/b/ novo.py')
    assert "wavg" in out and "calc.py:2" in out


def test_respeita_ignore_e_teste_so_parecido(repo: Path):
    (repo / "novo.py").write_text("# cpcheck: ignore" + COPIA)
    assert shell(repo) == ""


def test_pasta_sem_repositorio_nao_cria_indice(tmp_path: Path):
    solta = tmp_path / "solta"
    solta.mkdir()
    (solta / "a.py").write_text(COPIA)
    assert shell(solta) == "" and not (solta / ".cpcheck").exists()


def test_diz_quantas_ficaram_fora_do_aviso(repo: Path):
    (repo / "novo.py").write_text("".join(COPIA.replace("wavg", f"copia_{i}") for i in range(5)))
    out = shell(repo)
    assert "copia_2" in out and "copia_3`" not in out and "mais 2 funções" in out and "cpcheck diff" in out
