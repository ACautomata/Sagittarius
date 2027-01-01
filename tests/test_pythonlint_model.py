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

    def test_config_defaults_match_bundled_framework_bases(self) -> None:
        cfg = PythonRulesConfig()
        self.assertEqual(10, cfg.max_instance_attributes)
        for base in (
            "torch.nn.Module",
            "monai.transforms.Transform",
            "diffusers.ModelMixin",
            "unittest.TestCase",
            "pydantic.BaseModel",
        ):
            self.assertIn(base, cfg.allowed_bases)
        self.assertIn("pydantic.BaseModel", cfg.exempt_attribute_bases)
        self.assertIn(".git", cfg.excluded_dirs)

    def test_config_from_mapping_rejects_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"max_instance_attributes": 0})
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"max_instance_attributes": "ten"})
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"allowed_bases": "torch.nn.Module"})
        with self.assertRaises(ValueError):
            PythonRulesConfig.from_mapping({"exclude": [1, 2]})

    def test_config_from_mapping_partial_override_keeps_defaults(self) -> None:
        cfg = PythonRulesConfig.from_mapping({"max_instance_attributes": 4})
        self.assertEqual(4, cfg.max_instance_attributes)
        self.assertEqual(PythonRulesConfig().allowed_bases, cfg.allowed_bases)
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
        rules_without_context = rules.lint_sources({"adapters.py": sources["adapters.py"]}, ["adapters.py"])
        self.assertIn("PY201", {v.code for v in rules_without_context})

    def test_rule2_third_party_framework_base_configurable(self) -> None:
        src = "import torch.nn\nclass Net(torch.nn.Module):\n    pass\n"
        self.assertNotIn("PY201", self.codes(src))
        self.assertIn("PY201", self.codes(src, config=PythonRulesConfig.from_mapping({"allowed_bases": []})))

    def test_rule3_monolith_and_exemption(self) -> None:
        attrs = "\n".join(f"        self.a{i} = {i}" for i in range(11))
        big = f"class Big:\n    def __init__(self):\n{attrs}\n"
        self.assertIn("PY301", self.codes(big))
        ten_attrs = "\n".join(f"        self.a{i} = {i}" for i in range(10))
        ten = f"class Ten:\n    def __init__(self):\n{ten_attrs}\n"
        self.assertNotIn("PY301", self.codes(ten))
        dc = "@dataclass\n" + big
        self.assertNotIn("PY301", self.codes("from dataclasses import dataclass\n" + dc))
        pydantic_model = "from pydantic import BaseModel\n" + big.replace("class Big:", "class Big(BaseModel):")
        self.assertNotIn("PY301", self.codes(pydantic_model))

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
