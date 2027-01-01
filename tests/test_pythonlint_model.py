from __future__ import annotations

import unittest

from pythonlint.model import PythonRules, PythonRulesConfig


class PythonRulesModelTest(unittest.TestCase):
    def codes(
        self,
        source: str,
        path: str = "pkg/mod.py",
        config: PythonRulesConfig | None = None,
    ) -> set[str]:
        cfg = config or PythonRulesConfig()
        rules = PythonRules(cfg)
        violations = rules.check_sources({path: source}, {path: source}, [path])
        return {v.code for v in violations}

    def test_config_defaults_drop_framework_allowlist(self) -> None:
        cfg = PythonRulesConfig()
        self.assertEqual(10, cfg.max_instance_attributes)
        self.assertFalse(hasattr(cfg, "allowed_bases"))
        self.assertFalse(hasattr(cfg, "exempt_attribute_bases"))
        self.assertIn(".git", cfg.excluded_dirs)

    def test_config_from_mapping_rejects_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"max_instance_attributes": 0})
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"max_instance_attributes": "ten"})
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"exclude": [1, 2]})

    def test_config_from_mapping_ignores_retired_allowed_bases_key(self) -> None:
        cfg = PythonRulesConfig.from_mapping(
            {"allowed_bases": ["legacy.Base"], "max_instance_attributes": 4}
        )
        self.assertEqual(4, cfg.max_instance_attributes)
        self.assertFalse(hasattr(cfg, "allowed_bases"))
        self.assertEqual(PythonRulesConfig().excluded_dirs, cfg.excluded_dirs)

    def test_config_from_mapping_ignores_retired_exempt_attribute_bases_key(self) -> None:
        cfg = PythonRulesConfig.from_mapping(
            {"exempt_attribute_bases": ["pydantic.BaseModel"], "max_instance_attributes": 4}
        )
        self.assertEqual(4, cfg.max_instance_attributes)
        self.assertFalse(hasattr(cfg, "exempt_attribute_bases"))

    def test_config_from_mapping_partial_override_keeps_defaults(self) -> None:
        cfg = PythonRulesConfig.from_mapping({"max_instance_attributes": 4})
        self.assertEqual(4, cfg.max_instance_attributes)
        self.assertEqual(PythonRulesConfig().excluded_dirs, cfg.excluded_dirs)
        self.assertFalse(cfg.is_excluded("./vendor/mod.py"))

    def test_config_exclusions_normalize_paths(self) -> None:
        cfg = PythonRulesConfig.from_mapping({"exclude": ["vendor/*.py"]})
        self.assertTrue(cfg.is_excluded("./vendor/a.py"))
        self.assertTrue(cfg.is_excluded("vendor\\b.py"))
        self.assertFalse(cfg.is_excluded("pkg/vendor/c.py"))
        self.assertTrue(cfg.is_excluded_dir(".github/workflows"))
        self.assertTrue(cfg.is_excluded_dir("build/lib"))
        self.assertFalse(cfg.is_excluded_dir("pkg/sub"))
        self.assertFalse(cfg.is_excluded_dir("."))

    def test_syntax_error_reports_py000(self) -> None:
        self.assertEqual({"PY000"}, self.codes("def broken(:\n    pass\n"))

    def test_rule1_free_function_rejected(self) -> None:
        self.assertIn("PY101", self.codes("def do_work(x):\n    return x + 1\n"))

    def test_rule1_main_and_methods_allowed(self) -> None:
        src = (
            "def main() -> int:\n"
            "    return 0\n"
            "class Worker:\n"
            "    def run(self, items):\n"
            "        def inner():\n"
            "            return 1\n"
            "        return inner()\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n"
        )
        self.assertNotIn("PY101", self.codes(src))

    def test_rule1_module_lambda_rejected(self) -> None:
        self.assertIn("PY101", self.codes("handler = lambda x: x\n"))
        self.assertIn("PY101", self.codes("handler: object = lambda x: x\n"))

    def test_rule1_external_decorator_host_entry_allowed(self) -> None:
        sources = {
            "langchain_tool": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "def search(query: str) -> str:\n"
                "    return query\n"
            ),
            "aliased_tool": (
                "from langchain_core.tools import tool as external_tool\n"
                "@external_tool\n"
                "def search(query: str) -> str:\n"
                "    return query\n"
            ),
            "called_tool": (
                "from langchain_core.tools import tool\n"
                "@tool()\n"
                "def search(query: str) -> str:\n"
                "    return query\n"
            ),
            "module_qualified_tool": (
                "import fastmcp\n"
                "@fastmcp.tool()\n"
                "def ping() -> int:\n"
                "    return 1\n"
            ),
            "async_tool": (
                "from langchain_core.tools import tool\n"
                "@tool\n"
                "async def search(query: str) -> str:\n"
                "    return query\n"
            ),
        }
        for label, src in sources.items():
            with self.subTest(label):
                self.assertNotIn("PY101", self.codes(src))

    def test_rule1_host_object_decorator_single_hop_allowed(self) -> None:
        sources = {
            "from_import": (
                "from fastmcp import FastMCP\n"
                "mcp = FastMCP('server')\n"
                "@mcp.tool()\n"
                "def ping() -> int:\n"
                "    return 1\n"
            ),
            "annotated_module_call": (
                "import fastmcp\n"
                "mcp: fastmcp.FastMCP = fastmcp.FastMCP('server')\n"
                "@mcp.tool()\n"
                "def ping() -> int:\n"
                "    return 1\n"
            ),
            "bare_attribute": (
                "from fastmcp import FastMCP\n"
                "mcp = FastMCP('server')\n"
                "@mcp.tool\n"
                "def ping() -> int:\n"
                "    return 1\n"
            ),
        }
        for label, src in sources.items():
            with self.subTest(label):
                self.assertNotIn("PY101", self.codes(src))

    def test_rule1_local_and_untraceable_decorators_still_rejected(self) -> None:
        local_same_module = (
            "def register(fn):\n"
            "    return fn\n"
            "@register\n"
            "def handler() -> int:\n"
            "    return 1\n"
        )
        self.assertIn("PY101", self.codes(local_same_module))
        untraceable = "@server.tool()\ndef ping() -> int:\n    return 1\n"
        self.assertIn("PY101", self.codes(untraceable))
        multi_hop = (
            "from fastmcp import FastMCP\n"
            "mcp = FastMCP('server')\n"
            "alias = mcp\n"
            "@alias.tool()\n"
            "def ping() -> int:\n"
            "    return 1\n"
        )
        self.assertIn("PY101", self.codes(multi_hop))
        local_host = (
            "class FakeMcp:\n"
            "    def tool(self):\n"
            "        return lambda fn: fn\n"
            "mcp = FakeMcp()\n"
            "@mcp.tool()\n"
            "def ping() -> int:\n"
            "    return 1\n"
        )
        self.assertIn("PY101", self.codes(local_host))

    def test_rule1_cross_file_and_project_decorators_rejected(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        project_decorator = {
            "pkg/decorators.py": "def register(fn):\n    return fn\n",
            "pkg/handlers.py": (
                "from pkg.decorators import register\n"
                "@register\n"
                "def handle() -> int:\n"
                "    return 1\n"
            ),
        }
        violations = rules.check_sources(
            {"pkg/handlers.py": project_decorator["pkg/handlers.py"]},
            project_decorator,
            ["pkg/handlers.py"],
        )
        self.assertEqual(["PY101"], [v.code for v in violations])
        cross_file_assignment = {
            "pkg/server.py": "from fastmcp import FastMCP\nmcp = FastMCP('server')\n",
            "pkg/handlers.py": (
                "from pkg.server import mcp\n"
                "@mcp.tool()\n"
                "def ping() -> int:\n"
                "    return 1\n"
            ),
        }
        violations = rules.check_sources(
            {"pkg/handlers.py": cross_file_assignment["pkg/handlers.py"]},
            cross_file_assignment,
            ["pkg/handlers.py"],
        )
        self.assertEqual(["PY101"], [v.code for v in violations])

    def test_rule1_main_and_methods_ignore_decorator_source(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        src = (
            "from pkg.decorators import register\n"
            "@register\n"
            "def main() -> int:\n"
            "    return 0\n"
            "class Worker:\n"
            "    @register\n"
            "    def run(self) -> int:\n"
            "        return 1\n"
        )
        sources = {
            "pkg/decorators.py": "def register(fn):\n    return fn\n",
            "pkg/mod.py": src,
        }
        violations = rules.check_sources({"pkg/mod.py": src}, sources, ["pkg/mod.py"])
        self.assertEqual([], violations)

    def test_rule2_concrete_inheritance_rejected(self) -> None:
        self.assertIn("PY201", self.codes("class Base:\n    pass\nclass Child(Base):\n    pass\n"))

    def test_rule2_dataclass_parent_rejected(self) -> None:
        src = (
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class Base:\n"
            "    x: int = 0\n"
            "class Child(Base):\n"
            "    pass\n"
        )
        self.assertIn("PY201", self.codes(src))

    def test_rule2_protocol_abc_and_exceptions_allowed(self) -> None:
        src = (
            "from typing import Protocol\n"
            "from abc import ABC, abstractmethod\n"
            "class Repo(Protocol):\n"
            "    def get(self, key: str) -> str: ...\n"
            "class Service(ABC):\n"
            "    @abstractmethod\n"
            "    def run(self) -> None: ...\n"
            "class DomainError(Exception):\n"
            "    pass\n"
            "class ChildService(Service):\n"
            "    def run(self) -> None:\n"
            "        pass\n"
        )
        self.assertNotIn("PY201", self.codes(src))

    def test_rule2_cross_file_interface_allowed(self) -> None:
        cfg = PythonRulesConfig()
        rules = PythonRules(cfg)
        sources = {
            "ports.py": "from typing import Protocol\nclass Repo(Protocol):\n    def get(self) -> int: ...\n",
            "adapters.py": "from ports import Repo\nclass SqlRepo(Repo):\n    def get(self) -> int:\n        return 1\n",
        }
        violations = rules.check_sources({"adapters.py": sources["adapters.py"]}, sources, ["adapters.py"])
        self.assertEqual([], violations)

    def test_rule2_cross_file_local_concrete_inheritance_rejected(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "domain.py": "class Order:\n    pass\n",
            "service.py": "from domain import Order\nclass SpecialOrder(Order):\n    pass\n",
        }
        violations = rules.check_sources(
            {"service.py": sources["service.py"]}, sources, ["service.py"]
        )
        self.assertEqual(["PY201"], [v.code for v in violations])

    def test_rule2_cross_file_reexported_external_base_fails_closed(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "models.py": "from django.db.models import Model\n",
            "entities.py": "from models import Model\nclass Book(Model):\n    pass\n",
        }
        violations = rules.check_sources(
            {"entities.py": sources["entities.py"]}, sources, ["entities.py"]
        )
        self.assertEqual(["PY201"], [v.code for v in violations])

    def test_rule2_external_host_interfaces_allowed_without_framework_list(self) -> None:
        sources = {
            "django_model": "from django.db.models import Model\nclass Book(Model):\n    pass\n",
            "drf_serializer": (
                "from rest_framework.serializers import Serializer\n"
                "class BookSerializer(Serializer):\n    pass\n"
            ),
            "drf_view": (
                "from rest_framework.views import APIView\n"
                "class BookView(APIView):\n    pass\n"
            ),
            "torch_module": "import torch.nn\nclass Net(torch.nn.Module):\n    pass\n",
            "aliased_module": (
                "import django.db.models as models\nclass Author(models.Model):\n    pass\n"
            ),
            "unittest_case": "import unittest\nclass Case(unittest.TestCase):\n    pass\n",
            "stdlib_base": "from collections import UserDict\nclass Registry(UserDict):\n    pass\n",
        }
        for label, src in sources.items():
            with self.subTest(label):
                self.assertNotIn("PY201", self.codes(src))
        legacy_cfg = PythonRulesConfig.from_mapping({"allowed_bases": []})
        self.assertNotIn(
            "PY201",
            self.codes("import torch.nn\nclass Net(torch.nn.Module):\n    pass\n", config=legacy_cfg),
        )

    def test_rule2_unresolved_bare_base_fails_closed(self) -> None:
        self.assertIn("PY201", self.codes("class Book(Model):\n    pass\n"))
        self.assertIn("PY201", self.codes("import torch.nn\nclass Net(Module):\n    pass\n"))

    def test_rule2_local_bases_rejected_including_host_shell_subclass(self) -> None:
        self.assertIn("PY201", self.codes("class Base:\n    pass\nclass Child(Base):\n    pass\n"))
        shell = (
            "from django.db.models import Model\n"
            "class Book(Model):\n    pass\n"
            "class SpecialBook(Book):\n    pass\n"
        )
        self.assertIn("PY201", self.codes(shell))

    def test_rule2_builtin_type_bases_rejected(self) -> None:
        self.assertIn("PY201", self.codes("class Bag(dict):\n    pass\n"))
        self.assertIn("PY201", self.codes("class Items(list):\n    pass\n"))
        self.assertIn(
            "PY201", self.codes("import builtins\nclass Bag(builtins.dict):\n    pass\n")
        )

    def test_rule2_project_modules_ending_in_http_or_html_do_not_shadow_stdlib(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "foo/http.py": "class LocalBase:\n    pass\n",
            "bar/html.py": "class LocalHtmlBase:\n    pass\n",
            "handler.py": (
                "from http.server import BaseHTTPRequestHandler\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    pass\n"
            ),
            "parser.py": (
                "from html.parser import HTMLParser\n"
                "class Parser(HTMLParser):\n"
                "    pass\n"
            ),
        }
        violations = rules.check_sources(
            {"handler.py": sources["handler.py"], "parser.py": sources["parser.py"]},
            sources,
            ["handler.py", "parser.py"],
        )
        self.assertNotIn("PY201", {v.code for v in violations})

    def test_rule2_project_packages_ending_in_http_or_html_do_not_shadow_stdlib(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "foo/http/__init__.py": "class LocalBase:\n    pass\n",
            "bar/html/__init__.py": "class LocalHtmlBase:\n    pass\n",
            "handler.py": (
                "from http.server import BaseHTTPRequestHandler\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    pass\n"
            ),
            "parser.py": (
                "from html.parser import HTMLParser\n"
                "class Parser(HTMLParser):\n"
                "    pass\n"
            ),
        }
        violations = rules.check_sources(
            {"handler.py": sources["handler.py"], "parser.py": sources["parser.py"]},
            sources,
            ["handler.py", "parser.py"],
        )
        self.assertNotIn("PY201", {v.code for v in violations})

    def test_rule2_project_modules_ending_in_http_or_html_still_reject_local_bases(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "foo/http.py": "class LocalBase:\n    pass\n",
            "bar/html/__init__.py": "class LocalHtmlBase:\n    pass\n",
            "service.py": (
                "from foo.http import LocalBase\n"
                "from bar.html import LocalHtmlBase\n"
                "class Service(LocalBase):\n"
                "    pass\n"
                "class Page(LocalHtmlBase):\n"
                "    pass\n"
            ),
        }
        violations = rules.check_sources(
            {"service.py": sources["service.py"]}, sources, ["service.py"]
        )
        py201 = [v for v in violations if v.code == "PY201"]
        self.assertEqual(2, len(py201))

    def test_rule2_src_layout_module_identities(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "packages/common/src/sextans/__init__.py": "",
            "packages/common/src/sextans/common/__init__.py": "",
            "packages/common/src/sextans/common/http.py": "class LocalBase:\n    pass\n",
            "packages/common/src/sextans/adapters/handler.py": (
                "from http.server import BaseHTTPRequestHandler\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    pass\n"
            ),
            "packages/common/src/sextans/adapters/consumer.py": (
                "from sextans.common.http import LocalBase\n"
                "class Consumer(LocalBase):\n"
                "    pass\n"
            ),
        }
        linted = [
            "packages/common/src/sextans/adapters/handler.py",
            "packages/common/src/sextans/adapters/consumer.py",
        ]
        violations = rules.check_sources({p: sources[p] for p in linted}, sources, linted)
        py201_paths = [v.path for v in violations if v.code == "PY201"]
        self.assertEqual(["packages/common/src/sextans/adapters/consumer.py"], py201_paths)

    def test_rule2_exception_hierarchy_still_allowed(self) -> None:
        src = (
            "from fastapi import HTTPException\n"
            "class DomainError(Exception):\n    pass\n"
            "class NotFound(DomainError):\n    pass\n"
            "class ApiError(HTTPException):\n    pass\n"
        )
        self.assertNotIn("PY201", self.codes(src))

    def test_rule3_monolith_and_exemption(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        big = f"class Big:\n    def __init__(self):\n{attrs}\n"
        self.assertIn("PY301", self.codes(big))
        ten_attrs = "\n".join(f"        self.a{i} = {i}" for i in range(10))
        ten = f"class Ten:\n    def __init__(self):\n{ten_attrs}\n"
        self.assertNotIn("PY301", self.codes(ten))

    def test_rule3_host_interface_base_exempts_attribute_limit(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        body = f"    def __init__(self):\n{attrs}\n"
        cases = {
            "pydantic": "from pydantic import BaseModel\nclass Big(BaseModel):\n" + body,
            "django": "from django.db.models import Model\nclass Big(Model):\n" + body,
            "drf": "from rest_framework.serializers import Serializer\nclass Big(Serializer):\n" + body,
            "aliased_module": "import torch.nn as nn\nclass Big(nn.Module):\n" + body,
            "stdlib": "import unittest\nclass Big(unittest.TestCase):\n" + body,
        }
        for label, src in cases.items():
            with self.subTest(label):
                self.assertNotIn("PY301", self.codes(src))

    def test_rule3_non_host_class_over_limit_still_rejected(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        body = f"    def __init__(self):\n{attrs}\n"
        self.assertIn("PY301", self.codes("class Big:\n" + body))
        self.assertIn("PY301", self.codes("class Big(BaseModel):\n" + body))
        self.assertIn("PY301", self.codes("class Big(dict):\n" + body))
        shell = (
            "from django.db.models import Model\n"
            "class Book(Model):\n"
            "    pass\n"
            "class SpecialBook(Book):\n" + body
        )
        self.assertIn("PY301", self.codes(shell))
        local = "class Base:\n    pass\nclass Big(Base):\n" + body
        self.assertIn("PY301", self.codes(local))

    def test_rule3_interface_bases_do_not_exempt_attribute_limit(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        body = f"    def __init__(self):\n{attrs}\n"
        interface_cases = {
            "abc": "from abc import ABC\nclass Big(ABC):\n" + body,
            "protocol": "from typing import Protocol\nclass Big(Protocol):\n" + body,
        }
        for label, src in interface_cases.items():
            with self.subTest(label):
                self.assertIn("PY301", self.codes(src))
        mixed = "from abc import ABC\nfrom pydantic import BaseModel\nclass Big(ABC, BaseModel):\n" + body
        self.assertNotIn("PY301", self.codes(mixed))

    def test_rule3_reexported_external_base_fails_closed(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        body = f"    def __init__(self):\n{attrs}\n"
        rules = PythonRules(PythonRulesConfig())
        sources = {
            "models.py": "from django.db.models import Model\n",
            "entities.py": "from models import Model\nclass Big(Model):\n" + body,
        }
        violations = rules.check_sources(
            {"entities.py": sources["entities.py"]}, sources, ["entities.py"]
        )
        self.assertIn("PY301", {v.code for v in violations})

    def test_rule3_language_data_declarations_still_exempt(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        method = f"    def __init__(self):\n{attrs}\n"
        cases = {
            "dataclass": "from dataclasses import dataclass\n@dataclass\nclass Big:\n" + method,
            "namedtuple": "from typing import NamedTuple\nclass Big(NamedTuple):\n" + method,
            "typeddict": "from typing import TypedDict\nclass Big(TypedDict):\n" + method,
            "enum": "from enum import Enum\nclass Big(Enum):\n" + method,
        }
        for label, src in cases.items():
            with self.subTest(label):
                self.assertNotIn("PY301", self.codes(src))

    def test_rule3_custom_limit_and_slots(self) -> None:
        src = "class Slots:\n    __slots__ = (" + ", ".join(f'"a{i}"' for i in range(4)) + ")\n"
        cfg = PythonRulesConfig.from_mapping({"max_instance_attributes": 3})
        self.assertIn("PY301", self.codes(src, config=cfg))
        self.assertNotIn("PY301", self.codes(src))

    def test_rule3_dict_bag_rejected(self) -> None:
        self.assertIn("PY302", self.codes("class C:\n    def __init__(self):\n        self.context = {}\n"))
        self.assertIn("PY302", self.codes("class C:\n    def __init__(self):\n        self._state = dict()\n"))
        self.assertIn("PY302", self.codes("class C:\n    def __init__(self):\n        self.data: dict = {}\n"))
        self.assertNotIn("PY302", self.codes("class C:\n    def __init__(self):\n        self.context = tuple()\n"))

    def test_rule4_helper_private_and_nested(self) -> None:
        self.assertIn("PY401", self.codes("class StringHelper:\n    def foo(self):\n        pass\n"))
        self.assertIn("PY401", self.codes("class GitSupport:\n    def run(self):\n        pass\n"))
        self.assertIn("PY401", self.codes("class _Parser:\n    pass\n"))
        self.assertIn("PY402", self.codes("def f():\n    class Local:\n        pass\n    return Local\n"))
        self.assertIn("PY403", self.codes("class Math:\n    @staticmethod\n    def add(a, b):\n        return a + b\n"))

    def test_rule4_declarative_nested_class_exempt_any_name(self) -> None:
        src = (
            "class Outer:\n"
            "    class Metadata:\n"
            "        ordering = ['id']\n"
            "        verbose = True\n"
            "    class Settings:\n"
            "        timeout: int = 30\n"
        )
        self.assertNotIn("PY402", self.codes(src))
        self.assertNotIn("PY402", self.codes("class Outer:\n    class Meta:\n        ordering = ['id']\n"))
        self.assertNotIn("PY402", self.codes("class Outer:\n    class Config:\n        pass\n"))

    def test_rule4_nested_class_with_methods_or_bases_rejected(self) -> None:
        with_method = "class Outer:\n    class Inner:\n        def run(self):\n            pass\n"
        self.assertIn("PY402", self.codes(with_method))
        with_base = "class Outer:\n    class Inner(Base):\n        x = 1\n"
        self.assertIn("PY402", self.codes(with_base))
        with_non_declaration = "class Outer:\n    class Inner:\n        x = 1\n        if x:\n            pass\n"
        self.assertIn("PY402", self.codes(with_non_declaration))

    def test_rule4_function_local_class_still_rejected(self) -> None:
        self.assertIn("PY402", self.codes("def f():\n    class Local:\n        pass\n    return Local\n"))
        method_local = "class Outer:\n    def f(self):\n        class Local:\n            x = 1\n        return Local\n"
        self.assertIn("PY402", self.codes(method_local))

    def test_rule4_protocol_only_static_methods_exempt_from_py403(self) -> None:
        src = (
            "from typing import Protocol\n"
            "class Factory(Protocol):\n"
            "    @staticmethod\n"
            "    def create() -> int: ...\n"
        )
        self.assertNotIn("PY403", self.codes(src))

    def test_rule5_package_underscore(self) -> None:
        rules = PythonRules(PythonRulesConfig())
        v = rules.check_package_dirs(["src/foo_bar/__init__.py"])
        self.assertEqual(["PY501"], [x.code for x in v])
        self.assertEqual([], rules.check_package_dirs(["src/foo_bar.py"]))
        self.assertEqual([], rules.check_package_dirs([".hidden_dir/foo_bar.py"]))

    def test_rule6_imports(self) -> None:
        self.assertIn("PY601", self.codes("from . import sibling\n"))
        self.assertIn("PY602", self.codes("try:\n    import foo\nexcept ImportError:\n    foo = None\n"))
        self.assertIn("PY602", self.codes("try:\n    import foo\nfinally:\n    pass\n"))
        self.assertIn("PY603", self.codes("class A:\n    def f(self):\n        import os\n"))
        self.assertIn("PY603", self.codes("class A:\n    import os\n"))
        relative_in_try = self.codes("try:\n    from . import foo\nexcept ImportError:\n    foo = None\n")
        self.assertEqual({"PY601"}, relative_in_try)


if __name__ == "__main__":
    unittest.main()
