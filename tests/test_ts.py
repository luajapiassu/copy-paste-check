"""TS/TSX/JS: mesmas impressões do Python, a partir da árvore do tree-sitter."""
import io
import json
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("tree_sitter_typescript")

from copy_paste_check import hook, judge
from copy_paste_check.config import is_test_path
from copy_paste_check.extract import extract_functions
from copy_paste_check.index import Index

FMT = '''
export function formataHora(iso: string | null): string {
  if (!iso) return "-";
  const d = new Date(iso);
  const dia = String(d.getDate()).padStart(2, "0");
  const mes = String(d.getMonth() + 1).padStart(2, "0");
  return `${dia}/${mes} ${d.getHours()}h`;
}
'''
# outro nome, arrow no lugar de function, sem tipos, aspas simples, comentário
COPIA = '''
// quando foi
const quando = (valor) => {
  if (!valor) return '-';
  const x = new Date(valor); // data
  const a = String(x.getDate()).padStart(2, '0');
  const b = String(x.getMonth() + 1).padStart(2, '0');
  return `${a}/${b} ${x.getHours()}h`;
};
'''


def fns(src: str, path: str = "x.tsx"):
    return {f.qualname: f for f in extract_functions(textwrap.dedent(src), path, min_tokens=1)}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "fmt.ts").write_text(FMT, encoding="utf-8")
    return tmp_path


def _hook(path: Path, content: str, event="PreToolUse"):
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        hook.run(io.StringIO(json.dumps({"hook_event_name": event, "tool_name": "Write",
                                         "tool_input": {"file_path": str(path), "content": content}})))
    return buf.getvalue()


def test_acha_funcao_arrow_metodo_hook_e_teste():
    got = fns('''
        export default function Tela({ a }: Props) {
          const salvar = useCallback(async (v: string) => { await api(v); }, []);
          return <Botao onClick={() => salvar(a)} />;
        }
        const soma = (a: number, b: number) => a + b;
        class K { ler(p: string) { return p; } }
        describe("carteira", () => { it("soma 1.5", () => { expect(soma(1, 2)).toBe(3); }); });
        test("vazio", () => { assert.equal(soma(0, 0), 0); });
    ''')
    assert set(got) == {"Tela", "Tela.salvar", "soma", "K.ler", "carteira.test soma 1 5", "test vazio"}
    assert got["soma"].lineno == 6


def test_copia_com_outros_nomes_sem_tipos_e_como_arrow():
    a, b = fns(FMT)["formataHora"], fns(COPIA)["quando"]
    assert (a.h_struct, a.h_lit) == (b.h_struct, b.h_lit)
    assert a.h_exact != b.h_exact


def test_arrow_com_corpo_de_expressao_igual_a_return():
    a = fns("const f = (x: number) => x * 2 + 1;")["f"]
    assert a.h_struct == fns("function g(y) { return y * 2 + 1; }")["g"].h_struct
    assert a.h_struct == fns("const h = y => y * 2 + 1;")["h"].h_struct


@pytest.mark.parametrize("outra", [
    "const f = (x) => x * 2 - 1;",       # operador
    "const f = (x) => x.b * 2 + 1;",     # propriedade
    "const f = (x) => g(x) * 2 + 1;",    # chamada
])
def test_estrutura_diferente_nao_e_igual(outra):
    assert fns("const f = (x) => x * 2 + 1;")["f"].h_struct != fns(outra)["f"].h_struct


def test_comparacao_e_campo_do_objeto_contam():
    assert fns("const f = (a, b) => a < b;")["f"].h_struct != fns("const f = (a, b) => a > b;")["f"].h_struct
    assert fns("const f = (a) => ({ nome: a });")["f"].h_struct != fns("const f = (a) => ({ cnpj: a });")["f"].h_struct
    assert fns("const f = ({ nome }) => nome;")["f"].h_struct != fns("const f = ({ cnpj }) => cnpj;")["f"].h_struct


def test_jsx_muda_so_o_texto():
    a = fns('const A = () => <div className="x"><b>Um</b></div>;')["A"]
    b = fns('const B = () => <div className="x"><b>Dois</b></div>;')["B"]
    assert a.h_struct == b.h_struct and a.h_lit != b.h_lit
    assert a.h_struct != fns('const C = () => <div className="x"><i>Um</i></div>;')["C"].h_struct


def test_hook_bloqueia_copia_em_tsx(repo: Path):
    out = _hook(repo / "Tela.tsx", COPIA)
    assert "deny" in out and "formataHora" in out and "lib/fmt.ts:2" in out


def test_hook_respeita_ignore_em_ts(repo: Path):
    assert _hook(repo / "Tela.tsx", COPIA.replace("// quando foi", "// cpcheck: ignore")) == ""


def test_python_nao_e_candidata_de_ts(repo: Path):
    """Vocabulário igual em outra linguagem não dá para importar."""
    (repo / "fmt.py").write_text("def fmt_quando(iso):\n    return iso.getDate().padStart(2)\n")
    novo = "export function fmtData(iso: string) { return iso.getDate().padStart(2); }\n"
    (repo / "novo.ts").write_text(novo)
    idx = Index(repo)
    idx.scan()
    vistos = []
    judge.review(idx, [("novo.ts", extract_functions(novo, "novo.ts", 1, False))],
                 runner=lambda p, *a: vistos.append(p) or "1 | nenhuma | NAO EXISTE", execute=False)
    idx.close()
    assert "formataHora" in vistos[0] and "fmt.py" not in vistos[0] and "```ts" in vistos[0]


def test_scan_pula_build_e_declaracao(repo: Path):
    for rel in (".next/a.js", "apps/web/.next/b.js", "tipos.d.ts", "x.min.js"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("export function f(a) { return a; }")
    idx = Index(repo)
    idx.scan()
    paths = {p for (p,) in idx.db.execute("SELECT path FROM files")}
    idx.close()
    assert paths == {"lib/fmt.ts"}


def test_arquivo_de_teste_ts():
    assert is_test_path("apps/web/lib/a.test.ts") and is_test_path("a.spec.tsx") and is_test_path("src/__tests__/a.ts")
    assert not is_test_path("lib/backtest.ts") and not is_test_path("app/test/page.tsx")


def test_sem_tree_sitter_avisa_e_segue_so_com_python(repo: Path, monkeypatch, capsys):
    from copy_paste_check import index as index_mod
    monkeypatch.setattr(index_mod, "_installed", lambda m: not m.startswith("tree_sitter"))
    (repo / "a.py").write_text("def f(a):\n    return a\n")
    idx = Index(repo)
    idx.scan()
    paths = {p for (p,) in idx.db.execute("SELECT path FROM files")}
    idx.close()
    assert paths == {"a.py"} and "tree-sitter" in capsys.readouterr().err


def test_codigo_ts_quebrado_nao_trava():
    assert isinstance(extract_functions("const x = (((", "x.ts", 1), list)


def test_review_pula_funcao_curta_presa_ao_componente(repo: Path):
    """``const set = (x) => setForm((f) => ({...f, ...x}))`` usa o estado do componente: não dá para importar."""
    corpo = "const set = (p) => setForm((f) => ({ ...f, ...p }));"
    (repo / "A.tsx").write_text(f"export function A() {{ {corpo} return <Form set={{set}} />; }}")
    novo = f"export function Tela() {{ {corpo} return <Lista onMuda={{set}} cor=\"x\" />; }}\n{corpo.replace('set =', 'solta =')}"
    (repo / "B.tsx").write_text(novo)
    idx = Index(repo)
    idx.scan()
    vistos = []
    judge.review(idx, [("B.tsx", extract_functions(novo, "B.tsx", 1, False))],
                 runner=lambda p, *a: vistos.append(p) or "", execute=False)
    idx.close()
    assert "NOVA: solta" in vistos[0] and "NOVA: Tela.set" not in vistos[0]
