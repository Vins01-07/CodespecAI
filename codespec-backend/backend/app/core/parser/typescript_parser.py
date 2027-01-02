"""
TypeScript / TSX parser using tree-sitter-typescript.

Extracts:
- function_declaration, method_definition, arrow_function  → FunctionDef
- class_declaration, abstract_class_declaration            → ClassDef
- import_statement                                          → ImportDef
"""
from __future__ import annotations

from tree_sitter import Language, Node
import tree_sitter_typescript as ts_typescript

from app.core.parser.base import BaseParser
from app.models.parser_models import ClassDef, FunctionDef, ImportDef


_FUNC_TYPES = {
    "function_declaration",
    "function_expression",
    "generator_function_declaration",
    "generator_function",
}

_FUNCTION_NODE_TYPES = _FUNC_TYPES | {"arrow_function"}

_FUNCTION_DECLARATION_TYPES = {
    "function_declaration",
    "generator_function_declaration",
}

_METHOD_TYPES = {
    "method_definition",
    "public_field_definition",
}

_CLASS_TYPES = {
    "class_declaration",
    "abstract_class_declaration",
    "class",
}

_FUNCTION_SCOPE_NODE_TYPES = frozenset(_FUNCTION_NODE_TYPES | _CLASS_TYPES)


class TypeScriptParser(BaseParser):
    """Tree-sitter based parser for TypeScript (.ts / .tsx) source files."""

    @property
    def language(self) -> str:
        return "typescript"

    def _build_language(self) -> Language:
        return Language(ts_typescript.language_typescript())

    # ------------------------------------------------------------------
    # Functions
    # ------------------------------------------------------------------

    def _extract_functions(
        self, root: Node, source: bytes, file_path: str
    ) -> list[FunctionDef]:
        results: list[FunctionDef] = []
        self._walk_for_functions(root, source, file_path, results)
        return results

    def _walk_for_functions(
        self,
        node: Node,
        source: bytes,
        file_path: str,
        results: list[FunctionDef],
    ) -> None:
        for child in node.children:
            if child.type in _FUNCTION_NODE_TYPES:
                parent = child.parent
                is_variable_binding = (
                    parent is not None and parent.type == "variable_declarator"
                )
                if (
                    child.type in _FUNCTION_DECLARATION_TYPES
                    or is_variable_binding
                ):
                    results.append(
                        self._parse_function_node(child, source, file_path)
                    )
            # Recurse — but not into class bodies (handled separately)
            elif child.type not in _CLASS_TYPES:
                self._walk_for_functions(child, source, file_path, results)

    def _parse_function_node(
        self,
        node: Node,
        source: bytes,
        file_path: str,
        parent_function: str | None = None,
        class_name: str | None = None,
    ) -> FunctionDef:
        name = self._function_name(node, source)
        if node.type == "arrow_function":
            return self._parse_arrow(
                node, source, file_path, name, parent_function, class_name
            )
        return self._parse_function(
            node, source, file_path, name, parent_function, class_name
        )

    def _function_name(self, node: Node, source: bytes) -> str:
        parent = node.parent
        if parent and parent.type == "variable_declarator":
            binding = parent.child_by_field_name("name")
            if binding:
                return self._node_text(binding, source)

        name_node = node.child_by_field_name("name")
        if name_node:
            return self._node_text(name_node, source)

        row, column = node.start_point
        return f"<anonymous@{row + 1}:{column + 1}>"

    def _extract_nested_functions(
        self,
        node: Node,
        source: bytes,
        file_path: str,
        parent_function: str,
        class_name: str | None,
    ) -> list[FunctionDef]:
        results: list[FunctionDef] = []
        for child in node.children:
            if child.type in _FUNCTION_NODE_TYPES:
                results.append(
                    self._parse_function_node(
                        child,
                        source,
                        file_path,
                        parent_function=parent_function,
                        class_name=class_name,
                    )
                )
            elif child.type not in _CLASS_TYPES:
                results.extend(
                    self._extract_nested_functions(
                        child,
                        source,
                        file_path,
                        parent_function,
                        class_name,
                    )
                )
        return results

    def _parse_function(
        self,
        node: Node,
        source: bytes,
        file_path: str,
        name: str,
        parent_function: str | None = None,
        class_name: str | None = None,
    ) -> FunctionDef:
        params = self._parse_params(node, source)
        return_type = self._parse_return_type(node, source)
        body = node.child_by_field_name("body")
        calls = (
            self._walk_calls(
                body, source, skip_node_types=_FUNCTION_SCOPE_NODE_TYPES
            )
            if body
            else []
        )
        instantiations = self._walk_instantiations(body, source) if body else []
        uses = self._extract_ts_uses(node, body, source, instantiations)
        docstring = self._extract_jsdoc(node, source)
        nested_functions = (
            self._extract_nested_functions(
                body,
                source,
                file_path,
                f"{parent_function}::{name}" if parent_function else name,
                class_name,
            )
            if body
            else []
        )
        return FunctionDef(
            name=name,
            file_path=file_path,
            line_start=node.start_point[0] + 1,
            line_end=node.end_point[0] + 1,
            parameters=params,
            return_type=return_type,
            calls=calls,
            docstring=docstring,
            instantiations=instantiations,
            uses=uses,
            parent_function=parent_function,
            class_name=class_name,
            nested_functions=nested_functions,
        )

    def _parse_arrow(
        self,
        node: Node,
        source: bytes,
        file_path: str,
        name: str,
        parent_function: str | None = None,
        class_name: str | None = None,
    ) -> FunctionDef:
        params = self._parse_params(node, source)
        return_type = self._parse_return_type(node, source)
        body = node.child_by_field_name("body")
        calls = (
            self._walk_calls(
                body, source, skip_node_types=_FUNCTION_SCOPE_NODE_TYPES
            )
            if body
            else []
        )
        instantiations = self._walk_instantiations(body, source) if body else []
        uses = self._extract_ts_uses(node, body, source, instantiations)
        nested_functions = (
            self._extract_nested_functions(
                body,
                source,
                file_path,
                f"{parent_function}::{name}" if parent_function else name,
                class_name,
            )
            if body
            else []
        )
        return FunctionDef(
            name=name,
            file_path=file_path,
            line_start=node.start_point[0] + 1,
            line_end=node.end_point[0] + 1,
            parameters=params,
            return_type=return_type,
            calls=calls,
            docstring=None,
            instantiations=instantiations,
            uses=uses,
            parent_function=parent_function,
            class_name=class_name,
            nested_functions=nested_functions,
        )

    def _extract_ts_uses(
        self, node: Node, body_node: Node | None, source: bytes, instantiations: list[str]
    ) -> list[str]:
        """Collect referenced types and classes in TypeScript/JavaScript."""
        uses: set[str] = set()
        builtin_types = {
            "string", "number", "boolean", "any", "void", "unknown", "never",
            "null", "undefined", "symbol", "bigint", "object", "Function",
            "Array", "Record", "Promise", "this",
        }

        for inst in instantiations:
            c = inst.split(".")[-1]
            if c not in builtin_types:
                uses.add(c)

        def _walk_types(n: Node) -> None:
            if n.type == "type_identifier":
                t = self._node_text(n, source)
                if t not in builtin_types:
                    uses.add(t)
            elif n.type == "binary_expression":
                # Check `x instanceof User`
                op = n.child_by_field_name("operator")
                if op and self._node_text(op, source) == "instanceof":
                    right = n.child_by_field_name("right")
                    if right and right.type == "identifier":
                        t = self._node_text(right, source)
                        if t not in builtin_types:
                            uses.add(t)
            for child in n.children:
                _walk_types(child)

        _walk_types(node)
        return sorted(uses)

    def _parse_params(self, node: Node, source: bytes) -> list[str]:
        params_node = node.child_by_field_name("parameters")
        if not params_node:
            # Arrow functions may use a single `identifier` as param
            p = node.child_by_field_name("parameter")
            if p:
                return [self._node_text(p, source)]
            return []
        return [
            self._node_text(c, source)
            for c in params_node.children
            if c.type
            not in (",", "(", ")", "optional_parameter") and c.is_named
        ]

    def _parse_return_type(self, node: Node, source: bytes) -> str | None:
        rt = node.child_by_field_name("return_type")
        if rt:
            return self._node_text(rt, source).lstrip(":").strip()
        return None

    @staticmethod
    def _extract_jsdoc(node: Node, source: bytes) -> str | None:
        """Look for a /** ... */ comment immediately before `node`."""
        prev = node.prev_sibling
        while prev and prev.type in ("comment",):
            text = source[prev.start_byte : prev.end_byte].decode(
                "utf-8", errors="replace"
            )
            if text.startswith("/**"):
                return text.strip()
            prev = prev.prev_sibling
        return None

    # ------------------------------------------------------------------
    # Classes
    # ------------------------------------------------------------------

    def _extract_classes(
        self, root: Node, source: bytes, file_path: str
    ) -> list[ClassDef]:
        results: list[ClassDef] = []
        self._walk_for_classes(root, source, file_path, results)
        return results

    def _walk_for_classes(
        self,
        node: Node,
        source: bytes,
        file_path: str,
        results: list[ClassDef],
    ) -> None:
        for child in node.children:
            if child.type in _CLASS_TYPES:
                results.append(self._parse_class(child, source, file_path))
            elif child.type == "export_statement":
                for inner in child.children:
                    if inner.type in _CLASS_TYPES:
                        results.append(self._parse_class(inner, source, file_path))
            else:
                self._walk_for_classes(child, source, file_path, results)

    def _parse_class(self, node: Node, source: bytes, file_path: str) -> ClassDef:
        name_node = node.child_by_field_name("name")
        name = self._node_text(name_node, source) if name_node else "<anonymous>"
        bases = self._parse_heritage(node, source)
        body = node.child_by_field_name("body")
        methods: list[FunctionDef] = []
        if body:
            for child in body.children:
                if child.type in _METHOD_TYPES:
                    fn_name_node = child.child_by_field_name("name")
                    fn_name = (
                        self._node_text(fn_name_node, source)
                        if fn_name_node
                        else "<method>"
                    )
                    fn_body = child.child_by_field_name("value") or child.child_by_field_name("body")
                    params = self._parse_params(child, source)
                    rt = self._parse_return_type(child, source)
                    calls = (
                        self._walk_calls(
                            fn_body,
                            source,
                            skip_node_types=_FUNCTION_SCOPE_NODE_TYPES,
                        )
                        if fn_body
                        else []
                    )
                    instantiations = self._walk_instantiations(fn_body, source) if fn_body else []
                    uses = self._extract_ts_uses(child, fn_body, source, instantiations)
                    methods.append(
                        FunctionDef(
                            name=fn_name,
                            file_path=file_path,
                            line_start=child.start_point[0] + 1,
                            line_end=child.end_point[0] + 1,
                            parameters=params,
                            return_type=rt,
                            calls=calls,
                            docstring=self._extract_jsdoc(child, source),
                            class_name=name,
                            instantiations=instantiations,
                            uses=uses,
                            nested_functions=(
                                self._extract_nested_functions(
                                    fn_body,
                                    source,
                                    file_path,
                                    fn_name,
                                    name,
                                )
                                if fn_body
                                else []
                            ),
                        )
                    )
        return ClassDef(
            name=name,
            file_path=file_path,
            line_start=node.start_point[0] + 1,
            line_end=node.end_point[0] + 1,
            bases=bases,
            methods=methods,
            docstring=self._extract_jsdoc(node, source),
        )

    def _parse_heritage(self, class_node: Node, source: bytes) -> list[str]:
        heritage = []
        for child in class_node.children:
            if child.type == "class_heritage":
                for inner in child.children:
                    if inner.type == "extends_clause":
                        for t in inner.children:
                            if t.is_named and t.type not in ("extends",):
                                heritage.append(self._node_text(t, source))
                    elif inner.type == "implements_clause":
                        for t in inner.children:
                            if t.is_named and t.type not in ("implements",):
                                heritage.append(self._node_text(t, source))
                    elif inner.is_named and inner.type not in ("extends", "implements"):
                        heritage.append(self._node_text(inner, source))
        return heritage

    # ------------------------------------------------------------------
    # Imports
    # ------------------------------------------------------------------

    def _extract_imports(self, root: Node, source: bytes) -> list[ImportDef]:
        results: list[ImportDef] = []
        for child in root.children:
            if child.type == "import_statement":
                results.append(self._parse_import(child, source))
        return results

    def _parse_import(self, node: Node, source: bytes) -> ImportDef:
        source_node = node.child_by_field_name("source")
        module = ""
        if source_node:
            raw = self._node_text(source_node, source)
            module = raw.strip("'\"")
        names: list[str] = []
        for child in node.children:
            if child.type == "import_clause":
                for inner in child.children:
                    if inner.type == "named_imports":
                        for spec in inner.children:
                            if spec.type == "import_specifier":
                                names.append(self._node_text(spec, source))
                    elif inner.type == "identifier":
                        names.append(self._node_text(inner, source))
        is_relative = module.startswith(".")
        return ImportDef(module=module, names=names, is_relative=is_relative)
