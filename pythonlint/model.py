"""Domain rules and pure AST analysis for Python OOP/composition checks.

Rule codes:
    PY000  syntax error
    PY101  module-level free function (other than `main` or an external-source host entry)
           or module-level lambda assignment
    PY201  implementation inheritance outside interfaces / exceptions / data bases / external host bases
    PY301  non-exempt class owns more than max_instance_attributes instance attributes
    PY302  unstructured dict bag stored on self.context/state/data/options
    PY401  helper/utility class names or leading-underscore private class names
    PY402  nested classes (except pure declarative metadata) or classes inside functions
    PY403  utility bags made only of @staticmethod/@classmethod methods
    PY501  package directory names containing underscores
    PY601  relative imports
    PY602  imports wrapped in try/except blocks
    PY603  imports inside functions, methods, lambdas, or class bodies
"""

from __future__ import annotations

import ast
import builtins
import fnmatch
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

TRY_NODES = (ast.Try, ast.TryStar)
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
IMPORT_NODES = (ast.Import, ast.ImportFrom)

PROTOCOL_BASES = frozenset({"typing.Protocol", "typing_extensions.Protocol"})
ABC_BASES = frozenset({"abc.ABC"})
DATA_BASES = frozenset({
    "typing.NamedTuple", "typing_extensions.NamedTuple",
    "typing.TypedDict", "typing_extensions.TypedDict",
    "enum.Enum", "enum.IntEnum", "enum.StrEnum", "enum.Flag", "enum.IntFlag",
})
DATA_RAW_NAMES = frozenset({"NamedTuple", "TypedDict", "Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"})
DATACLASS_DECORATOR_NAMES = frozenset({"dataclass", "dataclasses.dataclass"})
BAG_ATTRIBUTE_NAMES = frozenset({"context", "state", "data", "options"})
BAG_TEMPLATES = frozenset({"dict", "typing.Dict", "Dict"})
BAG_VALUES = frozenset({"Any", "typing.Any", "object"})
BANNED_CLASS_NAMES = frozenset({
    "helper", "helpers", "util", "utils", "utility", "utilities",
    "support", "common", "misc", "miscellaneous", "tools",
})
BANNED_CLASS_SUFFIXES = (
    "Helper", "Helpers", "Util", "Utils", "Utility", "Utilities",
    "Support", "Common", "Misc", "Miscellaneous", "Tools",
)
BUILTIN_EXCEPTION_NAMES = frozenset(
    name
    for name, obj in vars(builtins).items()
    if isinstance(obj, type) and issubclass(obj, BaseException)
) | {"BaseException"}
SOURCE_ROOT_NAMES = frozenset({"src"})
DEFAULT_EXCLUDED_DIRS = [
    ".git", ".venv", "venv", "env", "node_modules", "__pycache__",
    "build", "dist", ".tox", ".nox", ".mypy_cache", ".pytest_cache",
]


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    code: str
    message: str

    def format(self) -> str:
        return f"{self.path}:{self.line}: {self.code} {self.message}"


@dataclass(frozen=True)
class LintReport:
    exit_code: int
    violations: list[Violation] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    checked_count: int = 0
    staged: bool = False


@dataclass(frozen=True)
class PythonRulesConfig:
    max_instance_attributes: int = 10
    excluded_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDED_DIRS))
    exclude: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_instance_attributes, bool)
            or not isinstance(self.max_instance_attributes, int)
            or self.max_instance_attributes < 1
        ):
            raise ValueError("max_instance_attributes must be a positive integer")

    @classmethod
    def string_list(cls, data: Mapping[str, Any], key: str, default: list[str]) -> list[str]:
        if key not in data:
            return list(default)
        value = data[key]
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{key} must be a list of strings")
        return list(value)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PythonRulesConfig:
        if not isinstance(data, Mapping):
            raise ValueError("python rules configuration must be a mapping")
        defaults = cls()
        raw_limit = data.get("max_instance_attributes", defaults.max_instance_attributes)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise ValueError("max_instance_attributes must be a positive integer")
        return cls(
            max_instance_attributes=raw_limit,
            excluded_dirs=cls.string_list(data, "excluded_dirs", defaults.excluded_dirs),
            exclude=cls.string_list(data, "exclude", defaults.exclude),
        )

    def is_excluded(self, rel_path: str) -> bool:
        normalized = rel_path.replace("\\", "/").removeprefix("./")
        return any(fnmatch.fnmatch(normalized, pattern) for pattern in self.exclude)

    def is_excluded_dir(self, rel_dir: str) -> bool:
        parts = [part for part in rel_dir.replace("\\", "/").split("/") if part and part != "."]
        return any(part.startswith(".") or part in self.excluded_dirs for part in parts)


@dataclass
class ModuleInfo:
    path: str
    tree: ast.Module
    aliases: dict[str, str]
    host_object_constructors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(cls, path: str, source: str) -> ModuleInfo:
        tree = ast.parse(source, filename=path)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if not isinstance(node, IMPORT_NODES):
                continue
            cursor = parents.get(node)
            in_scope = False
            while cursor is not None:
                if isinstance(cursor, SCOPE_NODES):
                    in_scope = True
                    break
                cursor = parents.get(cursor)
            if in_scope:
                continue
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        aliases[alias.asname] = alias.name
                    else:
                        top = alias.name.split(".")[0]
                        aliases[top] = top
            elif node.level == 0 and node.module:
                for alias in node.names:
                    if alias.name != "*":
                        aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        module = cls(path=path, tree=tree, aliases=aliases)
        module.host_object_constructors = module.find_host_object_constructors()
        return module

    def find_host_object_constructors(self) -> dict[str, str]:
        """Single-hop module-level `name = <call>` bindings and their constructors."""
        constructors: dict[str, str] = {}
        for statement in self.tree.body:
            if isinstance(statement, ast.Assign):
                targets = list(statement.targets)
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            else:
                continue
            value = statement.value
            if not isinstance(value, ast.Call):
                continue
            constructor = self.resolve_imported(value.func)
            if constructor is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    constructors[target.id] = constructor
        return constructors

    def resolve(self, node: ast.AST) -> str:
        return cast(str, self._walk_dotted(node, ast.unparse))

    def resolve_imported(self, node: ast.AST) -> str | None:
        """Canonical dotted name reached through import aliases, or None (fail closed)."""
        return self._walk_dotted(node, lambda _node: None)

    def _walk_dotted(
        self, node: ast.AST, fallback: Callable[[ast.AST], str | None]
    ) -> str | None:
        """Walk Name/Attribute/Subscript alias chains, delegating other nodes to fallback."""
        if isinstance(node, ast.Name):
            resolved = self.aliases.get(node.id)
            return resolved if resolved is not None else fallback(node)
        if isinstance(node, ast.Attribute):
            base = self._walk_dotted(node.value, fallback)
            return None if base is None else f"{base}.{node.attr}"
        if isinstance(node, ast.Subscript):
            return self._walk_dotted(node.value, fallback)
        return fallback(node)

    def is_host_object_decorator(
        self, target: ast.expr, is_external_source: Callable[[str], bool]
    ) -> bool:
        """Attribute on a host object whose constructor resolves to an external source."""
        if not isinstance(target, ast.Attribute):
            return False
        root: ast.expr = target
        while isinstance(root, ast.Attribute):
            root = root.value
        if not isinstance(root, ast.Name):
            return False
        constructor = self.host_object_constructors.get(root.id)
        return constructor is not None and is_external_source(constructor)


class ProjectIndex:
    def __init__(self, paths: Iterable[str] = ()) -> None:
        self.modules: dict[str, ModuleInfo] = {}
        self.by_name: dict[str, list[tuple[str, ast.ClassDef]]] = {}
        self.by_module: dict[str, dict[str, ast.ClassDef]] = {}
        self.module_names_by_path: dict[str, set[str]] = {}
        self.project_module_names: set[str] = set()
        self.known_paths: set[str] = {
            path.replace("\\", "/").removeprefix("./") for path in paths
        }
        self.interface_cache: dict[tuple[str, str], bool] = {}
        self.exception_cache: dict[tuple[str, str], bool] = {}

    def module_names_for(self, path: str) -> set[str]:
        """Importable dotted names for one project module.

        Names come from the repository-root path and, when the module lives
        under a non-package ``src`` directory, from that source root. Arbitrary
        path suffixes are never registered as top-level module names, so a
        module such as ``foo/http.py`` is ``foo.http`` and never shadows the
        stdlib top-level ``http`` package.
        """
        normalized = path.replace("\\", "/").removeprefix("./")
        if normalized.endswith(".py"):
            parts = normalized.removesuffix(".py").split("/")
        else:
            parts = normalized.split("/")
        if not parts or not all(parts):
            return set()
        module_parts = parts[:-1] if parts[-1] == "__init__" else parts
        if not module_parts:
            return set()
        names = {".".join(module_parts)}
        for index in range(len(parts) - 2, -1, -1):
            if parts[index] not in SOURCE_ROOT_NAMES:
                continue
            if "/".join(parts[: index + 1]) + "/__init__.py" in self.known_paths:
                continue
            relative = module_parts[index + 1 :]
            if relative:
                names.add(".".join(relative))
            break
        return names

    def add_module(self, module: ModuleInfo) -> None:
        self.modules[module.path] = module
        names = self.module_names_for(module.path)
        self.module_names_by_path[module.path] = names
        self.project_module_names.update(names)
        classes = {n.name: n for n in module.tree.body if isinstance(n, ast.ClassDef)}
        self.by_module[module.path] = classes
        for name, cls in classes.items():
            self.by_name.setdefault(name, []).append((module.path, cls))

    def is_external_source(self, canonical: str) -> bool:
        """True when the dotted name lives outside this project's module index.

        A name belongs to the project only when one of its module prefixes is a
        full importable name of a project module. Builtin names never count as
        a host interface, and names without a module part cannot be attributed
        to an external package (fail closed).
        """
        if "." not in canonical:
            return False
        if canonical == "builtins" or canonical.startswith("builtins."):
            return False
        parts = canonical.split(".")
        return not any(
            ".".join(parts[:length]) in self.project_module_names
            for length in range(1, len(parts))
        )

    def find_local_class(self, from_path: str, dotted: str) -> tuple[str, ast.ClassDef] | None:
        if "." not in dotted:
            local = self.by_module.get(from_path, {})
            if dotted in local:
                return from_path, local[dotted]
            candidates = self.by_name.get(dotted, [])
            return candidates[0] if len(candidates) == 1 else None
        module_part, class_name = dotted.rsplit(".", 1)
        for mod_path, cls in self.by_name.get(class_name, []):
            if module_part in self.module_names_by_path.get(mod_path, set()):
                return mod_path, cls
        return None

    def is_interface_class(self, mod_path: str, cls: ast.ClassDef, visiting: frozenset[str]) -> bool:
        key = (mod_path, cls.name)
        if key in self.interface_cache:
            return self.interface_cache[key]
        if key in visiting or not cls.bases:
            return False
        module = self.modules[mod_path]
        next_visiting = visiting | {key}
        for base_node in cls.bases:
            raw = ast.unparse(base_node)
            canonical = module.resolve(base_node)
            if canonical in PROTOCOL_BASES or canonical in ABC_BASES or raw in {"Protocol", "ABC"}:
                continue
            target = self.find_local_class(mod_path, canonical)
            if target is None or not self.is_interface_class(target[0], target[1], next_visiting):
                self.interface_cache[key] = False
                return False
        self.interface_cache[key] = True
        return True

    def is_interface_base(self, from_path: str, canonical: str, raw: str) -> bool:
        if canonical in PROTOCOL_BASES or canonical in ABC_BASES or raw in {"Protocol", "ABC"}:
            return True
        target = self.find_local_class(from_path, canonical)
        if target is None:
            return False
        return self.is_interface_class(target[0], target[1], frozenset())

    def is_exception_type(
        self,
        mod_path: str,
        canonical: str,
        raw: str,
        visiting: frozenset[tuple[str, str]] = frozenset(),
    ) -> bool:
        lookup = canonical.removeprefix("builtins.")
        if lookup in BUILTIN_EXCEPTION_NAMES or raw in BUILTIN_EXCEPTION_NAMES:
            return True
        target = self.find_local_class(mod_path, canonical)
        if target is None:
            return False
        t_mod_path, t_cls = target
        key = (t_mod_path, t_cls.name)
        if key in visiting:
            return False
        if key in self.exception_cache:
            return self.exception_cache[key]
        module = self.modules[t_mod_path]
        next_visiting = visiting | {key}
        result = False
        for base_node in t_cls.bases:
            b_canon = module.resolve(base_node)
            b_raw = ast.unparse(base_node)
            if self.is_exception_type(t_mod_path, b_canon, b_raw, next_visiting):
                result = True
                break
        self.exception_cache[key] = result
        return result


class ModuleChecker:
    def __init__(self, module: ModuleInfo, config: PythonRulesConfig, index: ProjectIndex) -> None:
        self.module = module
        self.config = config
        self.index = index
        self.parents: dict[ast.AST, ast.AST] = {
            child: node for node in ast.walk(module.tree) for child in ast.iter_child_nodes(node)
        }
        self.violations: list[Violation] = []

    def add(self, node: ast.AST, code: str, message: str) -> None:
        self.violations.append(
            Violation(self.module.path, getattr(node, "lineno", 1), code, message)
        )

    def has_ancestor(self, node: ast.AST, node_types: tuple[type, ...]) -> bool:
        cursor = self.parents.get(node)
        while cursor is not None:
            if isinstance(cursor, node_types):
                return True
            cursor = self.parents.get(cursor)
        return False

    def run(self) -> list[Violation]:
        self.check_functions()
        self.check_imports()
        for cls in (n for n in ast.walk(self.module.tree) if isinstance(n, ast.ClassDef)):
            self.check_class_shape(cls)
            self.check_inheritance(cls)
            self.check_attributes(cls)
        return self.violations

    def check_functions(self) -> None:
        for node in self.module.tree.body:
            targets: list[ast.expr] = []
            value: ast.AST | None = None
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
                value = node.value
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
                value = node.value
            if isinstance(value, ast.Lambda):
                names = [t.id for t in targets if isinstance(t, ast.Name)]
                label = names[0] if names else "<lambda>"
                self.add(
                    node,
                    "PY101",
                    f'module-level lambda "{label}" assigned to a variable is a free function; '
                    "encapsulate logic in object methods",
                )
        for node in ast.walk(self.module.tree):
            if not isinstance(node, DEF_NODES):
                continue
            if node.name == "main":
                continue
            if self.has_ancestor(node, (ast.ClassDef,)) or self.has_ancestor(node, FUNCTION_NODES):
                continue
            if any(self.is_host_entry_decorator(d) for d in node.decorator_list):
                continue
            self.add(
                node,
                "PY101",
                f'module-level free function "{node.name}" is not allowed; '
                "encapsulate logic in object methods (only `main` and external host "
                "entries are allowed)",
            )

    def is_host_entry_decorator(self, decorator: ast.expr) -> bool:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        canonical = self.module.resolve_imported(target)
        if canonical is not None and self.index.is_external_source(canonical):
            return True
        return self.module.is_host_object_decorator(target, self.index.is_external_source)

    def check_imports(self) -> None:
        for node in ast.walk(self.module.tree):
            if not isinstance(node, IMPORT_NODES):
                continue
            if isinstance(node, ast.ImportFrom) and node.level and node.level > 0:
                self.add(node, "PY601", "relative imports are forbidden; use absolute imports")
            elif self.has_ancestor(node, TRY_NODES):
                self.add(node, "PY602", "import wrapped in a try/except block; install required packages explicitly")
            elif self.has_ancestor(node, SCOPE_NODES):
                self.add(node, "PY603", "import inside a function, method or class body; move imports to module top level")

    def is_declarative_metadata_class(self, cls: ast.ClassDef) -> bool:
        if cls.bases:
            return False
        for stmt in cls.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Pass)):
                continue
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            return False
        return True

    def decorator_names(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> set[str]:
        names: set[str] = set()
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            names.add(self.module.resolve(target))
            names.add(ast.unparse(target))
        return names

    def check_class_shape(self, cls: ast.ClassDef) -> None:
        name = cls.name
        lowered = name.lower()
        stripped = name.lstrip("_").lower()
        if name.startswith("_"):
            self.add(cls, "PY401", f'private class name "{name}" (leading underscore) is forbidden')
        elif lowered in BANNED_CLASS_NAMES or stripped in BANNED_CLASS_NAMES or any(
            name.endswith(suffix) and len(name) > len(suffix) for suffix in BANNED_CLASS_SUFFIXES
        ):
            self.add(cls, "PY401", f'generic helper/utility class name "{name}" does not model a domain concept')

        if self.has_ancestor(cls, FUNCTION_NODES):
            self.add(cls, "PY402", f'class "{name}" is defined inside a function/method; define it at module level')
        else:
            parent = self.parents.get(cls)
            if isinstance(parent, ast.ClassDef) and not self.is_declarative_metadata_class(cls):
                self.add(
                    cls,
                    "PY402",
                    f'nested class "{name}" is not pure declarative metadata; only '
                    "field/assignment declarations (no methods, no base classes) may be nested",
                )

        methods = [n for n in cls.body if isinstance(n, DEF_NODES)]
        if methods and not cls.bases:
            if all(self.decorator_names(m) & {"staticmethod", "classmethod"} for m in methods):
                self.add(
                    cls,
                    "PY403",
                    f'class "{name}" contains only static/class methods and models a utility bag, not an object',
                )

    def is_external_host_base(self, base_node: ast.AST) -> bool:
        canonical = self.module.resolve_imported(base_node)
        if canonical is None:
            return False
        return self.index.is_external_source(canonical)

    def is_allowed_base(self, base_node: ast.AST, canonical: str, raw: str) -> bool:
        if self.index.is_interface_base(self.module.path, canonical, raw):
            return True
        if canonical in DATA_BASES or raw in DATA_RAW_NAMES:
            return True
        if self.index.is_exception_type(self.module.path, canonical, raw):
            return True
        return self.is_external_host_base(base_node)

    def check_inheritance(self, cls: ast.ClassDef) -> None:
        for base_node in cls.bases:
            canonical = self.module.resolve(base_node)
            raw = ast.unparse(base_node)
            if not self.is_allowed_base(base_node, canonical, raw):
                self.add(
                    cls,
                    "PY201",
                    f'class "{cls.name}" inherits implementation from "{raw}" ({canonical}); '
                    "use typing.Protocol or abc.ABC interfaces and composition, "
                    "or inherit only from an external host interface",
                )

    def is_attribute_limit_exempt(self, cls: ast.ClassDef) -> bool:
        for dec in self.decorator_names(cls):
            if dec in DATACLASS_DECORATOR_NAMES:
                return True
        for base_node in cls.bases:
            canonical = self.module.resolve(base_node)
            raw = ast.unparse(base_node)
            if canonical in DATA_BASES or raw in DATA_RAW_NAMES:
                return True
            if self.index.is_interface_base(self.module.path, canonical, raw):
                continue
            if self.is_external_host_base(base_node):
                return True
        return False

    def method_owner_name(self, method: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
        if "staticmethod" in self.decorator_names(method):
            return None
        positional = [*method.args.posonlyargs, *method.args.args]
        if positional and positional[0].arg != "cls":
            return positional[0].arg
        return "self"

    def is_bag_dict_value(self, value: ast.AST | None, annotation: ast.AST | None) -> bool:
        if isinstance(value, ast.Dict):
            return True
        if isinstance(value, ast.Call) and self.module.resolve(value.func) == "dict":
            return True
        if annotation is None:
            return False
        if isinstance(annotation, ast.Name) and annotation.id == "dict":
            return True
        if isinstance(annotation, ast.Subscript):
            container = self.module.resolve(annotation.value)
            if container in BAG_TEMPLATES and isinstance(annotation.slice, ast.Tuple):
                last = annotation.slice.elts[-1]
                last_name = self.module.resolve(last) if isinstance(last, ast.Name) else ast.unparse(last)
                return last_name in BAG_VALUES
        return False

    def collect_instance_attrs(self, cls: ast.ClassDef) -> tuple[set[str], list[tuple[ast.AST, str]]]:
        instance_attrs: set[str] = set()
        bag_nodes: list[tuple[ast.AST, str]] = []
        for method in (n for n in cls.body if isinstance(n, DEF_NODES)):
            owner = self.method_owner_name(method)
            if owner is None:
                continue
            for node in ast.walk(method):
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                    value: ast.AST | None = node.value
                    annotation: ast.AST | None = None
                elif isinstance(node, ast.AnnAssign):
                    targets = [node.target]
                    value = node.value
                    annotation = node.annotation
                else:
                    continue
                for target in targets:
                    if not isinstance(target, ast.Attribute) or not isinstance(target.ctx, ast.Store):
                        continue
                    if not isinstance(target.value, ast.Name) or target.value.id != owner:
                        continue
                    instance_attrs.add(target.attr)
                    if target.attr.lstrip("_") in BAG_ATTRIBUTE_NAMES and self.is_bag_dict_value(value, annotation):
                        bag_nodes.append((target, target.attr))
        for stmt in cls.body:
            if isinstance(stmt, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__slots__" for t in stmt.targets
            ):
                if isinstance(stmt.value, (ast.Tuple, ast.List)):
                    for elt in stmt.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            instance_attrs.add(elt.value)
        return instance_attrs, bag_nodes

    def check_attributes(self, cls: ast.ClassDef) -> None:
        instance_attrs, bag_nodes = self.collect_instance_attrs(cls)
        limit = self.config.max_instance_attributes
        if len(instance_attrs) > limit and not self.is_attribute_limit_exempt(cls):
            attrs_preview = ", ".join(sorted(instance_attrs))
            self.add(
                cls,
                "PY301",
                f'class "{cls.name}" owns {len(instance_attrs)} instance attributes '
                f"(limit {limit}: {attrs_preview}); split into cohesive collaborators and inject them",
            )
        for attr in sorted({a for _, a in bag_nodes}):
            node = next(n for n, a in bag_nodes if a == attr)
            self.add(
                node,
                "PY302",
                f'unstructured dict state bag "self.{attr}" bypasses the instance-attribute limit; '
                "use a typed collaborator or domain object",
            )


class PythonRules:
    def __init__(self, config: PythonRulesConfig) -> None:
        self.config = config

    def check_package_dirs(self, paths: list[str]) -> list[Violation]:
        bad_dirs: dict[str, None] = {}
        for rel_path in paths:
            parts = Path(rel_path).parts[:-1]
            for i in range(1, len(parts) + 1):
                rel_dir = "/".join(parts[:i])
                if self.config.is_excluded_dir(rel_dir) or self.config.is_excluded(rel_dir + "/*"):
                    continue
                if "_" in parts[i - 1]:
                    bad_dirs[rel_dir] = None
        return [
            Violation(
                d + "/",
                1,
                "PY501",
                f'package directory name "{Path(d).name}" contains an underscore; '
                "use nested packages (e.g. xxx/yyy instead of xxx_yyy)",
            )
            for d in sorted(bad_dirs)
        ]

    def check_sources(
        self,
        sources: dict[str, str],
        context: dict[str, str],
        package_paths: list[str],
    ) -> list[Violation]:
        index = ProjectIndex([*context, *sources])
        for path, source in sorted(context.items()):
            try:
                index.add_module(ModuleInfo.build(path, source))
            except SyntaxError:
                continue
        violations: list[Violation] = []
        for path in sorted(sources):
            if path not in index.modules:
                try:
                    index.add_module(ModuleInfo.build(path, sources[path]))
                except SyntaxError as exc:
                    violations.append(Violation(path, exc.lineno or 1, "PY000", f"syntax error: {exc.msg}"))
                    continue
            module = index.modules.get(path)
            if module is None:
                continue
            violations.extend(ModuleChecker(module, self.config, index).run())
        violations.extend(self.check_package_dirs(package_paths))
        unique = {(v.path, v.line, v.code, v.message): v for v in violations}
        return [unique[k] for k in sorted(unique)]

    def lint_sources(
        self,
        sources: dict[str, str],
        package_paths: list[str] | None = None,
    ) -> list[Violation]:
        paths = list(sources) if package_paths is None else package_paths
        return self.check_sources(sources, dict(sources), paths)
