"""Extrai funções de TS/TSX/JS com o tree-sitter, nas mesmas impressões digitais do Python (ver ``extract.py``).

Tipos, comentários, parênteses e o jeito de declarar não contam: ``function f(a: T) {…}``, ``const f = (a) => {…}``
e ``a => expr`` geram a mesma estrutura. Só fórmulas ficam de fora (são do Python/sympy).
"""

from __future__ import annotations

import re
from functools import lru_cache

import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from .extract import FunctionInfo, _digest, _words

FUNCS = {"function_declaration", "generator_function_declaration", "function_expression", "arrow_function",
         "method_definition"}
SKIP = {"comment", "type_annotation", "type_arguments", "type_parameters", "type_predicate_annotation",
        "asserts_annotation", "accessibility_modifier", "override_modifier", "readonly",
        "interface_declaration", "type_alias_declaration", "empty_statement"}
UNWRAP = {"as_expression", "satisfies_expression", "non_null_expression", "parenthesized_expression", "type_assertion"}
PUNCT = set("(){}[];,:.\"'`") | {"=>", "${", "...", "</", "/>", "const", "let", "var", "function", "return", "?."}
WRAPPERS = re.compile(r"^(React\.)?(useCallback|useMemo|memo|forwardRef|cache)$")
TEST_CALL = re.compile(r"^(test|it)\b")
LITERALS = {"string": "str", "number": "num", "string_fragment": "str", "regex": "regex", "true": "bool",
            "false": "bool", "jsx_text": "str"}


@lru_cache(maxsize=2)
def _parser(tsx: bool) -> Parser:
    lang = tree_sitter_typescript.language_tsx() if tsx else tree_sitter_typescript.language_typescript()
    return Parser(Language(lang))


def _text(node: Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _bound(node: Node | None, out: set[str]) -> None:
    """Nomes que um padrão cria (parâmetro, ``const {a, b: [c]} = …``), sem os valores padrão."""
    if node is None:
        return
    if node.type in ("identifier", "shorthand_property_identifier_pattern"):
        out.add(_text(node))
    elif node.type in ("required_parameter", "optional_parameter"):
        _bound(node.child_by_field_name("pattern"), out)
    elif node.type == "pair_pattern":
        _bound(node.child_by_field_name("value"), out)
    elif node.type in ("assignment_pattern", "object_assignment_pattern"):
        _bound(node.child_by_field_name("left"), out)
    elif node.type in ("formal_parameters", "object_pattern", "array_pattern", "rest_pattern"):
        for c in node.named_children:
            _bound(c, out)


def _walk(node: Node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.named_children))


def _params(fn: Node) -> Node | None:
    return fn.child_by_field_name("parameters") or fn.child_by_field_name("parameter")


def _local_names(fn: Node) -> set[str]:
    out: set[str] = set()
    for n in _walk(fn):
        if n.type in FUNCS:
            _bound(_params(n), out)
            if n is not fn and n.type == "function_declaration":
                _bound(n.child_by_field_name("name"), out)
        elif n.type == "variable_declarator":
            _bound(n.child_by_field_name("name"), out)
        elif n.type == "catch_clause":
            _bound(n.child_by_field_name("parameter"), out)
        elif n.type == "for_in_statement" and n.child_by_field_name("kind"):
            _bound(n.child_by_field_name("left"), out)
    return out


def _serialize(fn: Node, local: set[str]) -> tuple[list[str], list[str], list[str], list[str]]:
    """``(exato, estrutura, tokens, literais)``, com o mesmo papel de ``extract._serialize``."""
    mapping: dict[str, str] = {}
    exact: list[str] = []
    struct: list[str] = []
    toks: list[str] = []
    lits: list[str] = []

    def emit(e: str, s: str | None = None, t: str | None = None) -> None:
        exact.append(e)
        struct.append(e if s is None else s)
        toks.append(e if t is None else t)

    def ident(name: str) -> None:
        if name in local:
            emit(name, mapping.setdefault(name, f"v{len(mapping)}"), "v")
        else:
            emit(name)

    def group(kind: str, children) -> None:
        emit(kind)
        exact.append("(")
        struct.append("(")
        for c in children:
            visit(c)
        exact.append(")")
        struct.append(")")

    def function(node: Node) -> None:
        if any(c.type == "async" for c in node.children):
            emit("async")
        params, body = _params(node), node.child_by_field_name("body")
        single = params is not None and params.type != "formal_parameters"  # ``x => …`` = ``(x) => …``
        group("params", [params] if single else params.named_children if params else [])
        if body is not None and body.type != "statement_block":  # ``=> expr`` = ``{ return expr }``
            group("return_statement", [body])
        elif body is not None:
            for c in body.children:
                visit(c)

    def visit(node: Node) -> None:
        kind = node.type
        if kind in SKIP:
            return
        if kind in FUNCS:
            emit("fn")
            function(node)
        elif kind in UNWRAP:
            inner = [c for c in node.named_children if c.type not in SKIP]
            if inner:  # ``<T>x``: o valor é o último; ``x as T``: o primeiro
                visit(inner[-1] if kind == "type_assertion" else inner[0])
        elif kind in ("required_parameter", "optional_parameter"):
            visit(node.child_by_field_name("pattern") or node)
            if value := node.child_by_field_name("value"):
                visit(value)
        elif kind == "identifier":
            ident(_text(node))
        elif kind in ("property_identifier", "private_property_identifier", "statement_identifier"):
            emit("." + _text(node))
        elif kind in ("shorthand_property_identifier", "shorthand_property_identifier_pattern"):
            emit("." + _text(node))  # ``{ nome }`` = campo "nome" + variável nome: trocar o nome troca o campo
            ident(_text(node))
        elif kind in LITERALS:
            text = " ".join(_text(node).split())
            if kind == "string":
                text = text[1:-1]  # aspas simples = duplas
            if text or kind != "jsx_text":
                lits.append(text)
                emit(repr(text), LITERALS[kind], LITERALS[kind])
        elif not node.is_named:
            if kind not in PUNCT and not (kind in "<>" and not node.parent.type == "binary_expression"):
                emit(kind)
        elif node.child_count == 0:
            emit(kind if kind in ("this", "super", "null", "undefined") else _text(node))
        else:
            group(kind, node.children)

    function(fn)
    return exact, struct, toks, lits


def _vocab(fn: Node, name: str) -> str:
    out = _words(name)
    top = fn
    while top.parent is not None and top.parent.type not in ("program", "statement_block", "class_body"):
        top = top.parent
    if top.prev_named_sibling is not None and top.prev_named_sibling.type == "comment":  # JSDoc
        out += _words(_text(top.prev_named_sibling))
    for n in _walk(fn):
        if n.type.endswith("identifier") or n.type == "shorthand_property_identifier_pattern":
            out += _words(_text(n))
        elif n.type == "number" and _text(n) not in ("0", "1", "2"):
            out.append(f"n{_text(n)}")
    return " ".join(out)


def _title(call: Node) -> str:
    args = call.child_by_field_name("arguments")
    first = args.named_children[0] if args and args.named_children else None
    text = _text(first)[1:-1] if first is not None and first.type in ("string", "template_string") else ""
    return " ".join(re.sub(r"[.|`]", " ", text).split())  # ponto separa níveis do nome; | separa a resposta do review


def _name(fn: Node) -> tuple[str, Node] | None:
    """Nome e nó onde a declaração começa; None = callback anônimo (só conta dentro da função que o contém)."""
    if (own := fn.child_by_field_name("name")) is not None:
        return _text(own), fn
    node = fn.parent
    if node is not None and node.type == "arguments":
        call = node.parent
        callee = _text(call.child_by_field_name("function")) if call.child_by_field_name("function") else ""
        if TEST_CALL.match(callee):
            return f"test {_title(call)}", call
        if not WRAPPERS.match(callee):
            return None
        node = call.parent
    if node is not None and node.type in ("variable_declarator", "public_field_definition", "pair"):
        key = next((k for f in ("name", "key") if (k := node.child_by_field_name(f)) is not None), None)
        if key is not None and key.type in ("identifier", "property_identifier", "private_property_identifier"):
            return _text(key), node
    return None


def extract(source: str, path: str, min_tokens: int) -> list[FunctionInfo]:
    tree = _parser(not path.endswith((".ts", ".mts", ".cts"))).parse(source.encode("utf-8", errors="replace"))
    found: list[FunctionInfo] = []

    def visit(node: Node, prefix: str) -> None:
        for child in node.named_children:
            inner = prefix
            if child.type in FUNCS and (named := _name(child)):
                name, start = named
                exact, struct, toks, lits = _serialize(child, _local_names(child))
                if len(toks) >= min_tokens:
                    found.append(FunctionInfo(
                        path=path, qualname=prefix + name, lineno=start.start_point[0] + 1,
                        end_lineno=child.end_point[0] + 1, n_tokens=len(toks), h_exact=_digest(" ".join(exact)),
                        h_struct=_digest(" ".join(struct)), h_lit=_digest(" ".join(lits)), tokens=toks,
                        vocab=_vocab(child, name)))
                inner = f"{prefix}{name}."
            elif child.type in ("class_declaration", "class") and child.child_by_field_name("name"):
                inner = f"{prefix}{_text(child.child_by_field_name('name'))}."
            elif child.type == "call_expression" and _text(child.child_by_field_name("function") or child).startswith("describe"):
                inner = f"{prefix}{_title(child)}."
            visit(child, inner)

    try:
        visit(tree.root_node, "")
    except RecursionError:  # arquivo gerado/minificado com aninhamento absurdo
        return found
    return found
