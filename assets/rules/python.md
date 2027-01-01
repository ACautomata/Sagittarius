---
paths:
- "**/*.py"
- "*.py"
---

# Python Rules: OOP First, Composition Over Inheritance

Applies to all `*.py` files.

## 1. No Free Functions Except `main` and Host Entries

* Do not implement business or domain logic as module-level free functions. Encapsulate it in object methods.
* Module-level `def` is allowed for `main` and the minimal `if __name__ == "__main__":` entry-point glue.
* Exemptions: `@dataclass`, `NamedTuple`, `enum.Enum`, `typing.Protocol`, `abc.ABC`, type aliases, and module-level constants.

**Host entry (宿主入口).** A module-level `def` other than `main` is also allowed when it is directly decorated by a decorator from an external source, judged by the same source rule as Rule 2:

* an import alias that resolves to a full dotted name whose module is outside this project's module index (for example `from langchain_core.tools import tool` followed by `@tool`), including the call form `@tool()` and the module-qualified form `@fastmcp.tool()`;
* an attribute on a host object created by a single-hop module-level assignment, either `name = <call expression>` or annotated `name: T = <call expression>`, whose constructor resolves to an external source (for example `mcp = FastMCP(...)` followed by `@mcp.tool()`). Only a single hop within the same module counts.

Decorators from project-local code, unresolved names, and multi-hop or cross-file assignments are not host entries: they fail closed and still violate Rule 1.

**Why:** Free functions scatter state and behavior, reducing cohesion, testability, and reuse. Frameworks register module-level handlers through their own decorators; permitting externally sourced decorators keeps framework integration out of a framework allowlist.

## 2. No Implementation Inheritance — Use Interfaces, Host Interfaces, and Composition

* Do not use inheritance for implementation reuse. Extract reusable behavior into injected member objects.
* Use `typing.Protocol` or `abc.ABC` with `@abstractmethod` to define interfaces.
* Callers must depend on interfaces rather than concrete implementations.
* Do not create deep inheritance hierarchies.
* Do not inherit merely to share utility methods; compose a meaningful collaborator instead.

**Source-based judgment.** A base class is allowed only when it is an interface (`typing.Protocol`, `abc.ABC`, or a project interface inheriting only those), an exception (`Exception` subclasses and local exception chains), a language data declaration (`NamedTuple`, `TypedDict`, `Enum`), or a **host interface** (宿主接口): after resolving import aliases to a full dotted name, its module is not part of this project's module index (third-party packages and the standard library both count as external). There is no framework allowlist — Django, DRF, pydantic, LangChain, `unittest.TestCase`, or any other external package qualifies automatically by source. Builtin types such as `dict` or `list` are never host interfaces, and an unimported bare name (`class X(Model)` without a resolvable import) is not external: it fails closed and still violates Rule 2.

**Host shell (宿主外壳) and thin shell (薄壳).** A class that inherits a host interface is a host shell: it adapts the external framework to this project's ports. A host shell must stay thin — only declaration, translation, and delegation, with no business rules and no orchestration; its dependencies point inward only, and inner code must never depend on or inherit a host shell. Review enforces thin-shell discipline; lint only enforces the source rule below.

**No propagation (不扩散).** Only the direct base class is judged. A concrete class defined in this project is never an allowed base, including a host shell itself: `class SpecialBook(Book)` where `Book` inherits an external host interface is still an implementation-inheritance violation. Inherit the host interface directly in each host shell instead.

**Why:** Composition and interfaces reduce coupling and improve replaceability and testability; judging bases by source removes framework-specific allowlists and keeps project code from inheriting its own concrete classes.

## 3. Reject Large Monolithic Classes

* A class must not own more than 10 instance attributes, including dependencies, configuration objects, and mutable state stored on `self`.
* If more than 10 instance attributes are required, split the class into smaller, cohesive collaborators and inject them through composition.
* Each extracted class must represent a clear responsibility or domain concept.
* Do not bypass this rule by moving unrelated attributes into a generic `dict`, `context`, `state`, `data`, `options`, or similarly unstructured container.
* Do not create wrapper classes that merely hide excessive state without moving the corresponding behavior.
* Even below the limit, split a class if its attributes or methods belong to multiple independent responsibilities.
* Exemptions: language-level data declarations (`@dataclass`, `NamedTuple`, `TypedDict`, `Enum`) and classes that inherit a host interface (宿主接口: a direct base resolved to an external source, as defined in Rule 2) are exempt from the instance-attribute limit. Exempt classes still contain no substantial business or orchestration logic; a host shell stays thin.

**Why:** Excessive owned state usually indicates multiple responsibilities, low cohesion, and a God Object.

## 4. No Helper Classes or Private Classes

* Every class must model a meaningful domain concept, application role, interface, policy, service, repository, adapter, gateway, or infrastructure component.
* Do not create generic helper, utility, support, common, miscellaneous, or convenience classes.
* Do not create classes named `Helper`, `Utils`, `Utility`, `Common`, `Misc`, `Tools`, or equivalent variations.
* Do not create module-private classes whose names begin with an underscore, such as `_Parser` or `_State`.
* A class nested directly inside another class body is allowed only as pure declarative metadata (a `Meta`/`Config`-style block, regardless of its name): its body may contain only field/assignment declarations, a docstring, or `pass`, with no methods (`def`) and no base classes. A nested class that defines methods or inherits from a base class is forbidden; define it at module level. Classes defined inside functions or methods are always forbidden.
* Do not extract code into a class merely to reduce method length or satisfy another structural rule.
* Before introducing a class, its name must clearly answer: **What concept or architectural role does this object represent?**
* If no precise modeling name exists, redesign the responsibility instead of creating a generic class.
* Reusable behavior must be assigned to a meaningful collaborator whose state and operations form a cohesive abstraction.

**Why:** Classes are modeling constructs, not containers for displaced code. Generic or private implementation classes obscure responsibilities and weaken the architecture.

## 5. No Underscores in Package Names

* Replace package names such as `xxx_yyy` with nested packages such as `xxx/yyy`.

**Why:** Keep package names concise and express hierarchy through package structure.

## 6. Import Rules

* Use absolute imports, such as `src.demo.class`, instead of relative imports such as `.class`.
* Do not wrap imports in `try`/`except`; required packages must be installed explicitly.
* Place all imports at the top of the file. Do not import inside functions or methods.

**Why:** Keep dependencies explicit and avoid package-resolution and environment inconsistencies.

