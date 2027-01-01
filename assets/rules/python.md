---
paths:
- "**/*.py"
- "*.py"
---

# Python Rules: OOP First, Composition Over Inheritance

Applies to all `*.py` files.

## 1. No Free Functions Except `main`

* Do not implement business or domain logic as module-level free functions. Encapsulate it in object methods.
* Module-level `def` is allowed only for `main` and the minimal `if __name__ == "__main__":` entry-point glue.
* Exemptions: `@dataclass`, `NamedTuple`, `enum.Enum`, `typing.Protocol`, `abc.ABC`, type aliases, and module-level constants.

**Why:** Free functions scatter state and behavior, reducing cohesion, testability, and reuse.

## 2. No Implementation Inheritance — Use Interfaces and Composition

* Do not use inheritance for implementation reuse. Extract reusable behavior into injected member objects.
* Use `typing.Protocol` or `abc.ABC` with `@abstractmethod` to define interfaces.
* Callers must depend on interfaces rather than concrete implementations.
* Do not create deep inheritance hierarchies.
* Do not inherit merely to share utility methods; compose a meaningful collaborator instead.
* Exceptions are limited to inheritance required by third-party frameworks, including `torch.nn.Module`, `monai.transforms.Transform`, `diffusers.ModelMixin`, `abc.ABC`, and `typing.Protocol`.

**Why:** Composition and interfaces reduce coupling and improve replaceability and testability.

## 3. Reject Large Monolithic Classes

* A class must not own more than 10 instance attributes, including dependencies, configuration objects, and mutable state stored on `self`.
* If more than 10 instance attributes are required, split the class into smaller, cohesive collaborators and inject them through composition.
* Each extracted class must represent a clear responsibility or domain concept.
* Do not bypass this rule by moving unrelated attributes into a generic `dict`, `context`, `state`, `data`, `options`, or similarly unstructured container.
* Do not create wrapper classes that merely hide excessive state without moving the corresponding behavior.
* Even below the limit, split a class if its attributes or methods belong to multiple independent responsibilities.
* Exemptions: pure data structures such as dataclasses, DTOs, configuration schemas, serialization models, ORM entities, and framework-mandated containers, provided they contain no substantial business or orchestration logic.

**Why:** Excessive owned state usually indicates multiple responsibilities, low cohesion, and a God Object.

## 4. No Helper Classes or Private Classes

* Every class must model a meaningful domain concept, application role, interface, policy, service, repository, adapter, gateway, or infrastructure component.
* Do not create generic helper, utility, support, common, miscellaneous, or convenience classes.
* Do not create classes named `Helper`, `Utils`, `Utility`, `Common`, `Misc`, `Tools`, or equivalent variations.
* Do not create module-private classes whose names begin with an underscore, such as `_Parser` or `_State`.
* A class nested directly inside another class body is allowed only as pure declarative metadata (a `Meta`/`Config`-style block, regardless of its name): its body may contain only field/assignment declarations, with no methods (`def`) and no base classes. A nested class that defines methods or inherits from a base class is forbidden; define it at module level. Classes defined inside functions or methods are always forbidden.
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

