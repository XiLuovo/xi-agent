"""Shared Tree-sitter syntax facts for outlines and static import navigation.

No source code is executed. Language grammars are loaded only when parsing is
requested; ordinary chat and file tools do not initialize the parser backend.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import importlib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


_LANGUAGES = {
    ".py": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
}
_GRAMMARS = {
    "python": ("tree_sitter_python", "language", "tree-sitter-python"),
    "javascript": ("tree_sitter_javascript", "language", "tree-sitter-javascript"),
    "typescript": ("tree_sitter_typescript", "language_typescript", "tree-sitter-typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx", "tree-sitter-typescript"),
}


class ParserUnavailable(RuntimeError):
    """An installed parser/grammar is required; no silent legacy fallback."""


@dataclass(frozen=True, slots=True)
class ImportRef:
    level: int
    module: str
    name: str | None = None
    star: bool = False


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str
    kind: str
    line: int
    end_line: int
    start_byte: int
    end_byte: int
    signature: str
    owner: str | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.owner}.{self.name}" if self.owner else self.name

    @property
    def location(self) -> str:
        return f"L{self.line}" if self.line == self.end_line else f"L{self.line}-L{self.end_line}"


@dataclass(frozen=True, slots=True)
class ParsedModule:
    relative_path: str
    imports: tuple[ImportRef, ...] = ()
    defined: tuple[str, ...] = ()
    parse_failed: bool = False
    language: str = "python"
    symbols: tuple[Symbol, ...] = ()
    syntax_errors: int = 0
    parser_id: str = ""


def source_language(path: str | Path) -> str | None:
    return _LANGUAGES.get(Path(path).suffix.casefold())


@lru_cache(maxsize=None)
def parser_identity(language: str) -> str:
    try:
        engine = version("tree-sitter")
        grammar = version(_GRAMMARS[language][2])
    except (PackageNotFoundError, KeyError) as exc:
        raise ParserUnavailable(
            "Tree-sitter 或语言 grammar 未安装；请在 Xi 环境执行 python -m pip install -e .，且不要使用 -S"
        ) from exc
    return f"tree-sitter/{engine}:{language}/{grammar}:xi-syntax-v1"


def parser_metadata(languages: tuple[str, ...]) -> dict[str, object]:
    return {
        "engine": "tree-sitter",
        "schema_version": 1,
        "grammars": {language: parser_identity(language) for language in sorted(set(languages))},
    }


@lru_cache(maxsize=None)
def _language(language: str):
    try:
        from tree_sitter import Language
        module_name, entrypoint, _distribution = _GRAMMARS[language]
        grammar = importlib.import_module(module_name)
        return Language(getattr(grammar, entrypoint)())
    except (ImportError, AttributeError, ValueError) as exc:
        raise ParserUnavailable(
            f"无法加载 Tree-sitter {language} grammar；请安装 pyproject.toml 中的兼容版本"
        ) from exc


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _field(node, name: str):
    return node.child_by_field_name(name) if node is not None else None


def _fields(node, name: str):
    return [child for index, child in enumerate(node.children) if node.field_name_for_child(index) == name]


def _unwrap_python(node):
    return _field(node, "definition") if node.type == "decorated_definition" else node


def _python_module_name(node) -> str:
    if node is None:
        return ""
    if node.type == "dotted_name":
        return ".".join(_text(child) for child in node.named_children)
    if node.type == "import_prefix":
        return "." * _text(node).count(".")
    if node.type == "relative_import":
        return "".join(_python_module_name(child) for child in node.named_children)
    return _text(node)


def _bindings(node) -> list[str]:
    """Names introduced by a binding pattern, excluding properties/defaults/types."""
    if node is None:
        return []
    if node.type in {"identifier", "shorthand_property_identifier_pattern", "type_identifier"}:
        return [_text(node)]
    if node.type in {"assignment_pattern", "object_assignment_pattern"}:
        return _bindings(_field(node, "left"))
    if node.type == "pair_pattern":
        return _bindings(_field(node, "value"))
    if node.type in {"typed_parameter", "typed_default_parameter", "default_parameter", "required_parameter", "optional_parameter"}:
        named = _field(node, "name") or _field(node, "pattern")
        return _bindings(named or next((child for child in node.named_children if child.type not in {"type", "type_annotation"}), None))
    if node.type in {
        "pattern_list", "tuple_pattern", "list_pattern", "object_pattern", "array_pattern",
        "list_splat_pattern", "dictionary_splat_pattern", "rest_pattern",
    }:
        return [name for child in node.named_children for name in _bindings(child)]
    return []


def _parameters(node, language: str) -> str:
    if node is None:
        return ""
    parameters = node.named_children if node.type in {"parameters", "formal_parameters"} else [node]
    result = []
    for parameter in parameters:
        if parameter.type == "positional_separator":
            continue
        if parameter.type == "keyword_separator":
            result.append("*")
            continue
        names = _bindings(parameter)
        if not names:
            continue
        # Preserve argument names, not potentially large/default-value source.
        raw = _text(parameter).lstrip()
        prefix = "**" if raw.startswith("**") else "*" if raw.startswith("*") else "..." if raw.startswith("...") else ""
        result.append(prefix + "/".join(names))
    return ", ".join(result)


def _symbol(node, name: str, kind: str, signature: str, owner: str | None = None) -> Symbol:
    line = node.start_point.row + 1
    end_line = node.end_point.row + (1 if node.end_point.column else 0)
    return Symbol(name, kind, line, max(line, end_line), node.start_byte, node.end_byte, signature, owner)


def _python_facts(root) -> tuple[list[ImportRef], list[Symbol]]:
    imports: list[ImportRef] = []
    symbols: list[Symbol] = []

    def definition(node, owner: str | None = None):
        node = _unwrap_python(node)
        if node is None:
            return
        name = _text(_field(node, "name"))
        if not name:
            return
        if node.type == "function_definition":
            prefix = "async def" if any(child.type == "async" for child in node.children) else "def"
            qualified = f"{owner}.{name}" if owner else name
            signature = f"{prefix} {qualified}({_parameters(_field(node, 'parameters'), 'python')})"
            symbols.append(_symbol(node, name, "method" if owner else "function", signature, owner))
        elif node.type == "class_definition":
            bases = _field(node, "superclasses")
            names = [_text(child) for child in bases.named_children if child.type in {"identifier", "attribute"}] if bases else []
            signature = f"class {name}" + (f"({', '.join(names)})" if names else "")
            symbols.append(_symbol(node, name, "class", signature, owner))
            body = _field(node, "body")
            if body:
                for child in body.named_children:
                    unwrapped = _unwrap_python(child)
                    if unwrapped is not None and unwrapped.type == "function_definition":
                        definition(child, name)

    for original in root.named_children:
        node = _unwrap_python(original)
        if node is None:
            continue
        if node.type in {"import_statement", "import_from_statement"} and not node.has_error:
            if node.type == "import_statement":
                for target in _fields(node, "name"):
                    imports.append(ImportRef(0, _python_module_name(_field(target, "name") if target.type == "aliased_import" else target)))
            else:
                module = _python_module_name(_field(node, "module_name"))
                level = len(module) - len(module.lstrip("."))
                module = module[level:]
                if any(child.type == "wildcard_import" for child in node.named_children):
                    imports.append(ImportRef(level, module, star=True))
                for target in _fields(node, "name"):
                    name = _python_module_name(_field(target, "name") if target.type == "aliased_import" else target)
                    imports.append(ImportRef(level, module, name=name))
        elif node.type in {"function_definition", "class_definition"}:
            definition(original)
        elif node.type == "expression_statement":
            for expression in node.named_children:
                assignment = expression
                while assignment is not None and assignment.type == "assignment":
                    for name in _bindings(_field(assignment, "left")):
                        symbols.append(_symbol(assignment, name, "variable", f"constant {name}"))
                    assignment = _field(assignment, "right")
    return imports, symbols


def _literal_string(node) -> str | None:
    if node is None or node.type != "string" or node.has_error:
        return None
    text = _text(node)
    # Escaped/dynamic specifiers need loader semantics, so remain unresolved.
    if len(text) < 2 or text[0] not in {"'", '"'} or text[-1] != text[0] or "\\" in text:
        return None
    return text[1:-1]


def _js_imports(node) -> list[ImportRef]:
    source = _field(node, "source")
    if source is None or node.has_error:
        return []
    module = _literal_string(source)
    if module is None:
        return []
    names = []
    pending = list(node.named_children)
    while pending:
        child = pending.pop()
        if child.type in {"import_specifier", "export_specifier"}:
            names.append(_text(_field(child, "name")))
        elif child.type == "import_clause":
            if any(item.type in {"identifier", "namespace_import"} for item in child.named_children):
                names.append(None)
            pending.extend(item for item in child.named_children if item.type == "named_imports")
        elif child.type in {"named_imports", "export_clause"}:
            pending.extend(child.named_children)
    return [ImportRef(0, module, name=name) for name in reversed(names)] or [ImportRef(0, module)]


def _literal_require(node) -> ImportRef | None:
    if node is None or node.type != "call_expression" or _text(_field(node, "function")) != "require":
        return None
    args = _field(node, "arguments")
    if args is None or len(args.named_children) != 1:
        return None
    module = _literal_string(args.named_children[0])
    return ImportRef(0, module) if module is not None else None


def _js_facts(root, language: str) -> tuple[list[ImportRef], list[Symbol]]:
    imports: list[ImportRef] = []
    symbols: list[Symbol] = []
    functions = {"function_declaration", "generator_function_declaration", "function_expression", "generator_function", "arrow_function"}
    classes = {"class_declaration", "abstract_class_declaration", "class"}
    types = {"interface_declaration": "interface", "type_alias_declaration": "type", "enum_declaration": "enum", "internal_module": "namespace"}

    def function(node, name: str, location=None, owner: str | None = None):
        params = _field(node, "parameters") or _field(node, "parameter")
        prefix = "async function" if any(child.type == "async" for child in node.children) else "function"
        qualified = f"{owner}.{name}" if owner else name
        symbols.append(_symbol(location or node, name, "method" if owner else "function", f"{prefix} {qualified}({_parameters(params, language)})", owner))

    for original in root.named_children:
        if original.type in {"import_statement", "export_statement"}:
            imports.extend(_js_imports(original))
        node = (_field(original, "declaration") or _field(original, "value")) if original.type == "export_statement" else original
        if node is None:
            continue
        name = _text(_field(node, "name"))
        if node.type in functions:
            function(node, name or "default")
        elif node.type in classes and name:
            symbols.append(_symbol(node, name, "class", f"class {name}"))
            body = _field(node, "body")
            if body:
                for member in body.named_children:
                    if member.type in {"method_definition", "abstract_method_signature", "method_signature"}:
                        member_name = _text(_field(member, "name"))
                        if member_name:
                            function(member, member_name, owner=name)
        elif node.type in types and name:
            kind = types[node.type]
            symbols.append(_symbol(node, name, kind, f"{kind} {name}"))
        elif node.type in {"lexical_declaration", "variable_declaration"}:
            binding_kind = next((child.type for child in node.children if child.type in {"const", "let", "var"}), "const")
            for declaration in node.named_children:
                if declaration.type != "variable_declarator":
                    continue
                value = _field(declaration, "value")
                for binding in _bindings(_field(declaration, "name")):
                    if value is not None and value.type in functions:
                        function(value, binding, declaration)
                    else:
                        symbols.append(_symbol(declaration, binding, "variable", f"{binding_kind} {binding}"))
                reference = _literal_require(value)
                if reference is not None:
                    imports.append(reference)
        elif node.type == "expression_statement" and node.named_children:
            expression = node.named_children[0]
            if expression.type == "assignment_expression":
                expression = _field(expression, "right")
            reference = _literal_require(expression)
            if reference is not None:
                imports.append(reference)
    return imports, symbols


def parse_source(relative_path: str, source: str, *, language: str | None = None) -> ParsedModule:
    language = language or source_language(relative_path)
    if language not in _GRAMMARS:
        raise ValueError(f"不支持的结构解析语言：{relative_path}")
    identity = parser_identity(language)
    try:
        from tree_sitter import Parser
    except ImportError as exc:
        raise ParserUnavailable("Tree-sitter 未安装；请使用安装了 Xi 依赖的 Python 环境") from exc
    tree = Parser(_language(language)).parse(source.encode("utf-8"))
    root = tree.root_node
    errors = 0
    pending = [root] if root.has_error else []
    while pending:
        node = pending.pop()
        if node.type == "ERROR" or node.is_missing:
            errors += 1
        pending.extend(child for child in node.children if child.has_error or child.is_missing)
    try:
        imports, symbols = _python_facts(root) if language == "python" else _js_facts(root, language)
    except RecursionError:
        return ParsedModule(relative_path, parse_failed=True, language=language, syntax_errors=max(errors, 1), parser_id=identity)
    defined = tuple(dict.fromkeys(symbol.name for symbol in symbols if symbol.owner is None))
    return ParsedModule(
        relative_path, tuple(imports), defined, root.has_error, language,
        tuple(symbols), errors, identity,
    )


def outline(parsed: ParsedModule, limit: int) -> list[str]:
    imported = list(dict.fromkeys("." * item.level + item.module for item in parsed.imports))
    result = []
    if imported:
        result.append("imports: " + ", ".join(imported[:8]) + (", …" if len(imported) > 8 else ""))
    for symbol in parsed.symbols:
        if parsed.language == "python" and symbol.kind == "variable" and not symbol.name.isupper():
            continue
        result.append(f"{symbol.signature} [{symbol.location}]")
    if parsed.parse_failed:
        result.append("…（语法存在错误，仅展示可识别结构）")
    return result if len(result) <= limit else [*result[:limit], "…（符号已截断）"]
