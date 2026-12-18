"""Fail-closed UTF-8 evidence scan; findings expose rule IDs/counts only."""

import argparse
import ast
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
import tokenize
from types import MappingProxyType
from typing import Mapping, Never

from cardbi.security.safe_path import is_windows_reparse_point


_WINDOWS_SEPARATOR = r"(?:\\\\|[\\/])"
_AUTHORIZATION_DATA = re.compile(
    r"(?i)(?:authorization[_ -]?code|授权码)[\"']?\s*[:=,]\s*[\"']?(?!\*|null\b|None\b)[A-Za-z0-9]{3,}"
)
_RULES = {
    "dsn": re.compile(r"(?i)(?:mysql(?:\+[a-z0-9_]+)?|postgres(?:ql)?|mssql|redis)://[^\s\"']+"),
    "personal_path": re.compile(
        rf"(?i)(?:[A-Z]:{_WINDOWS_SEPARATOR}Users{_WINDOWS_SEPARATOR}[^\s\"']+"
        rf"|/(?:home|Users)/[^\s\"']+|[\\/](?:\.smartbiaic)[\\/][^\s\"']+)"
    ),
    "source_command": re.compile(
        r"(?i)(?:\bsmartbiaic(?:\.exe)?\s+(?:businessView\s+query|login|query|export|execute)\b[^\r\n]*"
        r"|[\"'][^\"'\r\n]*smartbiaic(?:\.exe)?[\"']\s*,\s*[\"']businessView[\"']\s*,\s*[\"']query[\"'])"
    ),
    "authorization_data": _AUTHORIZATION_DATA,
    "source_rows": re.compile(
        r"交易时间\s*[,\t].*系统流水号.*(?:机构编号|交易金额)|\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}[^\r\n]*[,\t][^\r\n]*(?:成功|失败)"
    ),
}
_CREDENTIAL_NAME = r"(?:password|passwd|secret|api[_-]?key|access[_-]?token|session[_-]?cookie)"
_QUOTED_CREDENTIAL = re.compile(
    rf"(?i)[\"']?{_CREDENTIAL_NAME}[\"']?[ \t]*[:=]\s*(?:[rubf]{{0,2}})?"
    rf"(?P<quote>[\"'])(?P<value>[^\r\n\"']{{3,}})(?P=quote)"
)
_BARE_CREDENTIAL = re.compile(
    rf"(?i)[\"']?{_CREDENTIAL_NAME}[\"']?[ \t]*[:=][ \t]*"
    rf"(?P<value>(?![\"'])[A-Za-z0-9][^\s,;\"']{{2,}})"
)
_MULTILINE_CREDENTIAL_HEADER = re.compile(
    rf"(?i)(?:^|[{{,][ \t]*)(?P<key>[\"']?{_CREDENTIAL_NAME}[\"']?)[ \t]*:[ \t]*"
    rf"(?:[|>](?:[1-9][+-]?|[+-][1-9]?)?)?[ \t]*(?:\#[^\r\n]*)?$"
)
_CREDENTIAL_NAME_SEARCH = re.compile(_CREDENTIAL_NAME, re.IGNORECASE)
_SYNTHETIC_CREDENTIAL_REFERENCE = re.compile(r"SYNTHETIC_CREDENTIAL(?:_[0-9]+)?\Z")
_APPROVED_CREDENTIAL_PLACEHOLDERS = frozenset(
    {
        "SET_FROM_APPROVED_SECRET_STORE",
        "GENERATE_A_32_CHARACTER_URL_SAFE_PASSWORD",
        "SET_IN_MANAGED_NODE_ENVIRONMENT",
        "GENERATE_A_32_TO_128_CHARACTER_URL_SAFE_PASSWORD",
        "GENERATE_A_DIFFERENT_32_TO_128_CHARACTER_URL_SAFE_PASSWORD",
        "GENERATE_A_DIFFERENT_32_TO_128_CHARACTER_URL_SAFE_SECRET",
        "SET_FROM_A_DIFFERENT_APPROVED_SECRET",
    }
)
_PLACEHOLDER_REFERENCE = re.compile(
    r"(?:\$\{[A-Z][A-Z0-9_]*\}|\$[A-Z][A-Z0-9_]*|\{[A-Z][A-Z0-9_]*\}|CARDBI_[A-Z0-9_]+)"
)
_PAN = re.compile(r"(?<![A-Za-z0-9])(?:\d[ -]?){11,18}\d(?![A-Za-z0-9])")
_PAN_FIELD = re.compile(
    r"(?i)(?:\bpan\b|card[_ -]?number|卡号)[\"']?\s*[:=]\s*[\"']?((?:\d[ -]?){11,18}\d)"
)
_MAX_FILE_BYTES = 8 * 1024 * 1024
_TEXT_EXTENSIONS = frozenset(
    {
        ".bat",
        ".cfg",
        ".cmd",
        ".css",
        ".csv",
        ".example",
        ".gitignore",
        ".htm",
        ".html",
        ".ini",
        ".js",
        ".json",
        ".jsx",
        ".lock",
        ".mako",
        ".md",
        ".ps1",
        ".py",
        ".sh",
        ".sha256",
        ".sql",
        ".svg",
        ".toml",
        ".ts",
        ".tsv",
        ".tsx",
        ".txt",
        ".typed",
        ".xml",
        ".yaml",
        ".yml",
    }
)
_TEXT_FILENAMES = frozenset(
    {
        ".dockerignore",
        ".editorconfig",
        ".gitattributes",
        ".gitignore",
        "dockerfile",
        "complete",
        "license",
        "makefile",
    }
)
_CONTAINER_EXTENSIONS = frozenset(
    {
        ".7z",
        ".bmp",
        ".doc",
        ".docm",
        ".docx",
        ".gif",
        ".gz",
        ".ico",
        ".jpeg",
        ".jpg",
        ".ods",
        ".odt",
        ".pdf",
        ".png",
        ".ppt",
        ".pptm",
        ".pptx",
        ".rar",
        ".tar",
        ".tif",
        ".tiff",
        ".webp",
        ".xls",
        ".xlsb",
        ".xlsm",
        ".xlsx",
        ".zip",
    }
)
_CONTAINER_MAGIC = (
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x1f\x8b",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"BM",
    b"II*\x00",
    b"MM\x00*",
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    b"Rar!\x1a\x07",
    b"7z\xbc\xaf\x27\x1c",
)


def _luhn(value: str) -> bool:
    digits = [int(x) for x in value if x.isascii() and x.isdigit()]
    if not 12 <= len(digits) <= 19 or len(set(digits)) < 2:
        return False
    total = 0
    for index, digit in enumerate(reversed(digits)):
        doubled = digit * 2 if index % 2 else digit
        total += doubled - 9 if doubled > 9 else doubled
    return total % 10 == 0


def _approved_placeholder(value: str) -> bool:
    normalized = value.strip("\"'")
    return (
        normalized in _APPROVED_CREDENTIAL_PLACEHOLDERS
        or _PLACEHOLDER_REFERENCE.fullmatch(normalized) is not None
    )


def _credential_count(text: str) -> int:
    starts = {
        match.start()
        for match in _QUOTED_CREDENTIAL.finditer(text)
        if not _approved_placeholder(match.group("value"))
    }
    for match in _BARE_CREDENTIAL.finditer(text):
        value = match.group("value")
        if _approved_placeholder(value):
            continue
        starts.add(match.start())
    starts.update(_multiline_credential_starts(text))
    return len(starts)


def _multiline_credential_starts(text: str) -> set[int]:
    lines = text.splitlines(keepends=True)
    starts: set[int] = set()
    offset = 0
    for index, line in enumerate(lines):
        header = _MULTILINE_CREDENTIAL_HEADER.search(line.rstrip("\r\n"))
        line_offset = offset
        offset += len(line)
        if header is None:
            continue
        base_indent = len(line) - len(line.lstrip(" \t"))
        for candidate_line in lines[index + 1 :]:
            stripped = candidate_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(candidate_line) - len(candidate_line.lstrip(" \t"))
            if indent <= base_indent:
                break
            value_match = re.match(
                r"(?:[rubf]{0,2})?(?P<quote>[\"'])(?P<quoted>[^\r\n\"']{3,})(?P=quote)"
                r"|(?P<bare>[A-Za-z0-9][^\s,;\"']{2,})",
                candidate_line.lstrip(" \t"),
                re.IGNORECASE,
            )
            if value_match is None:
                break
            value = value_match.group("quoted") or value_match.group("bare")
            if value is not None and not _approved_placeholder(value):
                starts.add(line_offset + header.start("key"))
            break
    return starts


def _credential_target(node: ast.expr | None) -> bool:
    if isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Attribute):
        name = node.attr
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        name = node.value
    elif (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        name = node.slice.value
    else:
        literal_name = _static_literal_text(node) if node is not None else None
        if literal_name is None:
            return False
        name = literal_name
    return _CREDENTIAL_NAME_SEARCH.search(name) is not None


def _literal_text(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Constant):
        return None
    if isinstance(node.value, str):
        return node.value
    if isinstance(node.value, bytes):
        return node.value.decode("utf-8", errors="ignore")
    return None


def _static_literal_text(node: ast.AST) -> str | None:
    direct = _literal_text(node)
    if direct is not None:
        return direct
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _static_literal_text(node.left)
        right = _static_literal_text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _contains_nonempty_text_literal(node: ast.AST) -> bool:
    return any(bool(_literal_text(item)) for item in ast.walk(node))


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _credential_constructor(node: ast.Call) -> bool:
    if _credential_target(node.func):
        return True
    if not isinstance(node.func, ast.Attribute) or not isinstance(node.func.value, ast.Name):
        return False
    owner = node.func.value.id
    return bool(owner[:1].isupper() and _CREDENTIAL_NAME_SEARCH.search(owner))


def _call_credential_candidates(node: ast.Call) -> tuple[ast.AST, ...]:
    name = _call_name(node).casefold()
    if name == "smartbisecret":
        candidates = [node.args[1]] if len(node.args) >= 2 else []
        candidates.extend(
            item.value
            for item in node.keywords
            if item.arg and _CREDENTIAL_NAME_SEARCH.search(item.arg)
        )
        return tuple(candidates)
    if _credential_constructor(node):
        return (*node.args, *(item.value for item in node.keywords))
    if name == "field":
        return tuple(
            item.value for item in node.keywords if item.arg in {"default", "default_factory"}
        )
    if name in {"getenv", "get"}:
        fallback_candidates: list[ast.AST] = []
        if len(node.args) >= 2:
            fallback_candidates.append(node.args[1])
        fallback_candidates.extend(item.value for item in node.keywords if item.arg == "default")
        return tuple(fallback_candidates)
    return ()


@dataclass(frozen=True, slots=True)
class _CredentialBindings:
    root_scope: int
    assignments: Mapping[int, Mapping[str, tuple[ast.AST, ...]]]
    local_names: Mapping[int, frozenset[str]]
    parents: Mapping[int, int | None]
    scope_kinds: Mapping[int, str]
    node_scopes: Mapping[int, int]


class _CredentialBindingCollector(ast.NodeVisitor):
    def __init__(self, tree: ast.AST) -> None:
        self.root_scope = id(tree)
        self._scope_stack = [self.root_scope]
        self.assignments: dict[int, dict[str, list[ast.AST]]] = {self.root_scope: {}}
        self.local_names: dict[int, set[str]] = {self.root_scope: set()}
        self.parents: dict[int, int | None] = {self.root_scope: None}
        self.scope_kinds: dict[int, str] = {self.root_scope: "module"}
        self.node_scopes: dict[int, int] = {}

    @property
    def current_scope(self) -> int:
        return self._scope_stack[-1]

    def visit(self, node: ast.AST) -> None:
        self.node_scopes[id(node)] = self.current_scope
        super().visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Store):
            self.local_names[self.current_scope].add(node.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.assignments[self.current_scope].setdefault(target.id, []).append(node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and node.value is not None:
            self.assignments[self.current_scope].setdefault(node.target.id, []).append(node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        if isinstance(node.target, ast.Name):
            self.assignments[self.current_scope].setdefault(node.target.id, []).append(node.value)
        self.generic_visit(node)

    def _visit_arguments_in_enclosing_scope(self, arguments: ast.arguments) -> None:
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if arguments.vararg is not None and arguments.vararg.annotation is not None:
            self.visit(arguments.vararg.annotation)
        if arguments.kwarg is not None and arguments.kwarg.annotation is not None:
            self.visit(arguments.kwarg.annotation)
        for positional_default in arguments.defaults:
            self.visit(positional_default)
        for keyword_default in arguments.kw_defaults:
            if keyword_default is not None:
                self.visit(keyword_default)

    def _visit_function_body(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        body: Sequence[ast.stmt | ast.expr],
    ) -> None:
        scope = id(node)
        self.assignments[scope] = {}
        self.local_names[scope] = {
            argument.arg
            for argument in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            )
        }
        if node.args.vararg is not None:
            self.local_names[scope].add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            self.local_names[scope].add(node.args.kwarg.arg)
        self.parents[scope] = self.current_scope
        self.scope_kinds[scope] = "function"
        self._scope_stack.append(scope)
        try:
            for item in body:
                self.visit(item)
        finally:
            self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.local_names[self.current_scope].add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_arguments_in_enclosing_scope(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)
        self._visit_function_body(node, node.body)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)  # type: ignore[arg-type]

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_arguments_in_enclosing_scope(node.args)
        self._visit_function_body(node, (node.body,))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.local_names[self.current_scope].add(node.name)
        for item in (*node.decorator_list, *node.bases):
            self.visit(item)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)
        scope = id(node)
        self.assignments[scope] = {}
        self.local_names[scope] = set()
        self.parents[scope] = self.current_scope
        self.scope_kinds[scope] = "class"
        self._scope_stack.append(scope)
        try:
            for class_statement in node.body:
                self.visit(class_statement)
        finally:
            self._scope_stack.pop()


def _credential_value_bindings(tree: ast.AST) -> _CredentialBindings:
    collector = _CredentialBindingCollector(tree)
    collector.visit(tree)
    assignments = {
        scope: {
            name: tuple(
                sorted(
                    values,
                    key=lambda value: (
                        getattr(value, "lineno", 0),
                        getattr(value, "col_offset", 0),
                    ),
                )
            )
            for name, values in names.items()
        }
        for scope, names in collector.assignments.items()
    }
    return _CredentialBindings(
        root_scope=collector.root_scope,
        assignments=assignments,
        local_names={scope: frozenset(names) for scope, names in collector.local_names.items()},
        parents=collector.parents,
        scope_kinds=collector.scope_kinds,
        node_scopes=collector.node_scopes,
    )


def _credential_binding_candidate(
    node: ast.Name,
    bindings: _CredentialBindings,
) -> tuple[int, ast.AST] | None:
    scope = bindings.node_scopes.get(id(node), bindings.root_scope)
    position = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
    crossed_function = bindings.scope_kinds.get(scope) == "function"
    while True:
        kind = bindings.scope_kinds.get(scope, "module")
        skip_class_locals = kind == "class" and crossed_function
        if not skip_class_locals and node.id in bindings.local_names.get(scope, frozenset()):
            preceding = tuple(
                candidate
                for candidate in bindings.assignments.get(scope, {}).get(node.id, ())
                if (getattr(candidate, "lineno", 0), getattr(candidate, "col_offset", 0)) < position
            )
            return (scope, preceding[-1]) if preceding else None
        if kind == "function":
            crossed_function = True
        parent = bindings.parents.get(scope)
        if parent is None:
            return None
        scope = parent


def _credential_value_is_sensitive(
    node: ast.AST,
    bindings: _CredentialBindings | None = None,
    resolving: frozenset[tuple[int, str]] = frozenset(),
) -> bool:
    value = _static_literal_text(node)
    if value is not None:
        return len(value) >= 3 and not _approved_placeholder(value)
    if isinstance(node, ast.Constant):
        if node.value is None or isinstance(node.value, bool):
            return False
        return len(str(node.value)) >= 3
    if isinstance(node, ast.Name):
        if _SYNTHETIC_CREDENTIAL_REFERENCE.fullmatch(node.id):
            return False
        if bindings is None:
            return False
        candidate = _credential_binding_candidate(node, bindings)
        if candidate is None:
            return False
        scope, value_node = candidate
        key = (scope, node.id)
        if key in resolving:
            return False
        return _credential_value_is_sensitive(value_node, bindings, resolving | {key})
    if isinstance(node, ast.JoinedStr):
        return _contains_nonempty_text_literal(node)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _contains_nonempty_text_literal(node)
    if isinstance(node, ast.Call):
        candidates = _call_credential_candidates(node)
        return any(
            _credential_value_is_sensitive(candidate, bindings, resolving)
            for candidate in candidates
        )
    return False


def _function_credential_defaults(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> Iterator[ast.expr]:
    positional = [*node.args.posonlyargs, *node.args.args]
    if node.args.defaults:
        positional_defaults = zip(
            positional[-len(node.args.defaults) :], node.args.defaults, strict=True
        )
        for argument, default in positional_defaults:
            if _CREDENTIAL_NAME_SEARCH.search(argument.arg):
                yield default
    for argument, kw_default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
        if kw_default is not None and _CREDENTIAL_NAME_SEARCH.search(argument.arg):
            yield kw_default


def _python_credential_count(text: str) -> int:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _credential_count(text)
    bindings = _credential_value_bindings(tree)
    findings: set[tuple[int, int, str]] = set()
    for node in ast.walk(tree):
        value = _literal_text(node)
        if value is not None and _credential_count(value):
            findings.add((getattr(node, "lineno", 0), getattr(node, "col_offset", 0), "embedded"))
        if isinstance(node, ast.Assign) and any(_credential_target(item) for item in node.targets):
            if _credential_value_is_sensitive(node.value, bindings):
                findings.add((node.lineno, node.col_offset, "assignment"))
        elif isinstance(node, ast.AnnAssign) and _credential_target(node.target):
            if node.value is not None and _credential_value_is_sensitive(node.value, bindings):
                findings.add((node.lineno, node.col_offset, "assignment"))
        elif isinstance(node, ast.keyword) and node.arg is not None:
            if _CREDENTIAL_NAME_SEARCH.search(node.arg) and _credential_value_is_sensitive(
                node.value, bindings
            ):
                findings.add((node.lineno, node.col_offset, "keyword"))
        elif isinstance(node, ast.Dict):
            for mapping_key, mapping_value in zip(node.keys, node.values, strict=True):
                if _credential_target(mapping_key) and _credential_value_is_sensitive(
                    mapping_value, bindings
                ):
                    findings.add((node.lineno, node.col_offset, "mapping"))
        elif isinstance(node, ast.Call) and _credential_constructor(node):
            if any(
                _credential_value_is_sensitive(item, bindings)
                for item in _call_credential_candidates(node)
            ):
                findings.add((node.lineno, node.col_offset, "constructor"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for default in _function_credential_defaults(node):
                if _credential_value_is_sensitive(default, bindings):
                    findings.add((node.lineno, node.col_offset, "default"))
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT and _credential_count(token.string):
                findings.add((token.start[0], token.start[1], "comment"))
    except IndentationError, tokenize.TokenError:
        return max(len(findings), _credential_count(text))
    return len(findings)


def _authorization_key(node: ast.AST | None) -> str | None:
    value = _static_literal_text(node) if node is not None else None
    if value is None:
        return None
    return value if _authorization_name(value) else None


def _authorization_name(value: str) -> bool:
    normalized = value.casefold().replace("-", "_").replace(" ", "_")
    return "authorization_code" in normalized or "授权码" in value


def _authorization_target(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Name):
        value = node.id
    elif isinstance(node, ast.Attribute):
        value = node.attr
    else:
        literal_value = _static_literal_text(node) if node is not None else None
        return literal_value is not None and _authorization_name(literal_value)
    return _authorization_name(value)


def _authorization_value_is_sensitive(node: ast.AST) -> bool:
    value = _static_literal_text(node)
    if value is None:
        if not isinstance(node, ast.Call):
            return False
        name = _call_name(node).casefold()
        candidates: tuple[ast.AST, ...] = ()
        if name == "field":
            candidates = tuple(
                item.value for item in node.keywords if item.arg in {"default", "default_factory"}
            )
        elif name in {"getenv", "get"}:
            fallback: list[ast.AST] = []
            if len(node.args) >= 2:
                fallback.append(node.args[1])
            fallback.extend(item.value for item in node.keywords if item.arg == "default")
            candidates = tuple(fallback)
        return any(_authorization_value_is_sensitive(candidate) for candidate in candidates)
    normalized = value.strip().casefold()
    return bool(normalized) and normalized not in {"none", "null"} and set(normalized) != {"*"}


def _function_authorization_defaults(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> Iterator[ast.expr]:
    positional = [*node.args.posonlyargs, *node.args.args]
    if node.args.defaults:
        for argument, default in zip(
            positional[-len(node.args.defaults) :], node.args.defaults, strict=True
        ):
            if _authorization_name(argument.arg):
                yield default
    for argument, kw_default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
        if kw_default is not None and _authorization_name(argument.arg):
            yield kw_default


def _python_authorization_count(text: str) -> int:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return len(_AUTHORIZATION_DATA.findall(text))
    findings: set[tuple[int, int, str]] = set()
    for node in ast.walk(tree):
        value = _literal_text(node)
        if value is not None and _AUTHORIZATION_DATA.search(value):
            findings.add((getattr(node, "lineno", 0), getattr(node, "col_offset", 0), "embedded"))
        if isinstance(node, ast.Assign) and any(
            _authorization_target(item) for item in node.targets
        ):
            if _authorization_value_is_sensitive(node.value):
                findings.add((node.lineno, node.col_offset, "assignment"))
        elif isinstance(node, ast.AnnAssign) and _authorization_target(node.target):
            if node.value is not None and _authorization_value_is_sensitive(node.value):
                findings.add((node.lineno, node.col_offset, "assignment"))
        elif isinstance(node, ast.keyword) and node.arg is not None:
            if _authorization_name(node.arg) and _authorization_value_is_sensitive(node.value):
                findings.add((node.lineno, node.col_offset, "keyword"))
        elif isinstance(node, ast.Dict):
            for key, item in zip(node.keys, node.values, strict=True):
                if _authorization_key(key) is not None and _authorization_value_is_sensitive(item):
                    findings.add((node.lineno, node.col_offset, "mapping"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for default in _function_authorization_defaults(node):
                if _authorization_value_is_sensitive(default):
                    findings.add((node.lineno, node.col_offset, "default"))
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT and _AUTHORIZATION_DATA.search(token.string):
                findings.add((token.start[0], token.start[1], "comment"))
    except IndentationError, tokenize.TokenError:
        return max(len(findings), len(_AUTHORIZATION_DATA.findall(text)))
    return len(findings)


def scan_text(text: str) -> dict[str, int]:
    """Never return matches, excerpts, row numbers or input names."""
    findings = {
        rule: len(pattern.findall(text)) for rule, pattern in _RULES.items() if pattern.search(text)
    }
    credential_count = _credential_count(text)
    if credential_count:
        findings["credential"] = credential_count
    spans = {match.span(1) for match in _PAN_FIELD.finditer(text)}
    spans.update(match.span() for match in _PAN.finditer(text) if _luhn(match.group()))
    if spans:
        findings["full_pan"] = len(spans)
    return dict(sorted(findings.items()))


@dataclass(frozen=True, slots=True)
class ScanResult:
    files_scanned: int
    findings: Mapping[str, int]

    @property
    def clean(self) -> bool:
        return not self.findings

    def to_json(self) -> str:
        return json.dumps(
            {
                "schema_version": 1,
                "event": "P0_EVIDENCE_SCAN",
                "files_scanned": self.files_scanned,
                "findings": dict(self.findings),
                "clean": self.clean,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


def _safe_file(path: Path) -> bool:
    absolute = path.absolute()
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        details = current.lstat()
        if stat.S_ISLNK(details.st_mode) or is_windows_reparse_point(details):
            return False
    return True


def scan_paths(paths: Sequence[Path]) -> ScanResult:
    findings: dict[str, int] = {}
    files = 0
    seen: set[Path] = set()

    def record(rule: str, count: int = 1) -> None:
        findings[rule] = findings.get(rule, 0) + count

    def visit(path: Path) -> None:
        nonlocal files
        absolute = path.absolute()
        if absolute in seen:
            return
        seen.add(absolute)
        try:
            if any(part.casefold() in {".env", ".idea", ".smartbiaic"} for part in absolute.parts):
                record("unsafe_path")
                return
            if not _safe_file(path):
                record("unsafe_path")
                return
            details = path.lstat()
            if stat.S_ISDIR(details.st_mode):
                for child in sorted(path.iterdir()):
                    visit(child)
                return
            if not stat.S_ISREG(details.st_mode) or details.st_size > _MAX_FILE_BYTES:
                record("unscannable")
                return
            files += 1
            suffix = path.suffix.casefold()
            if suffix in _CONTAINER_EXTENSIONS:
                record("unscannable_container")
                return
            if suffix not in _TEXT_EXTENSIONS and path.name.casefold() not in _TEXT_FILENAMES:
                record("unscannable")
                return
            content = path.read_bytes()
            if any(content.startswith(magic) for magic in _CONTAINER_MAGIC) or (
                len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP"
            ):
                record("unscannable_container")
                return
            if len(content) > _MAX_FILE_BYTES or b"\0" in content:
                record("unscannable")
                return
            text = content.decode("utf-8")
            file_findings = scan_text(text)
            if suffix == ".py":
                credential_count = _python_credential_count(text)
                if credential_count:
                    file_findings["credential"] = credential_count
                else:
                    file_findings.pop("credential", None)
                authorization_count = _python_authorization_count(text)
                if authorization_count:
                    file_findings["authorization_data"] = authorization_count
                else:
                    file_findings.pop("authorization_data", None)
            for rule, count in file_findings.items():
                record(rule, count)
        except OSError, UnicodeError, ValueError:
            record("unscannable")

    for path in paths:
        visit(path)
    return ScanResult(files, MappingProxyType(dict(sorted(findings.items()))))


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("invalid scan arguments")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--tracked", action="store_true")
    parser.add_argument("--evidence-root", required=True)
    try:
        args = parser.parse_args(argv)
        root = Path(args.evidence_root)
        if not root.is_dir() or not _safe_file(root):
            raise ValueError
        paths = [root]
        if args.tracked:
            listing = subprocess.run(
                ["git", "ls-files", "-z"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            for name in listing.stdout.decode("utf-8").split("\0"):
                if not name:
                    continue
                path = Path(name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError
                paths.append(path)
        result = scan_paths(paths)
        print(result.to_json())
        return 0 if result.clean else 40
    except ValueError, OSError, UnicodeError, subprocess.SubprocessError:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "event": "P0_ERROR",
                    "exit_code": 10,
                    "safe_error_code": "SCAN_INVALID",
                },
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 10
    except Exception:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "event": "P0_ERROR",
                    "exit_code": 60,
                    "safe_error_code": "SCAN_INTERNAL",
                },
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 60


if __name__ == "__main__":
    raise SystemExit(main())
