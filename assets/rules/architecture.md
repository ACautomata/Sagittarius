## Module Placement: Inner/Outer Separation, Then Business Grouping

* **Separate inner from outer by reason for change:**
  * *Inner (core)*: code that changes for business reasons — domain models, business rules, use cases, and the interfaces they own. For non-CRUD projects: the core logic the project exists to implement.
  * *Outer (adapters)*: code that changes for technology reasons — database implementations, web/API layers, external formats, I/O.
* **Group the inner area by business module. Not by technical layer, not by single use case:**
  * Use cases that share one domain model go into one business package.
  * Flat layer folders (`domain/`, `application/`, `adapter/` spanning all businesses) mix unrelated businesses inside each layer. Do not use them as the top-level split of the inner area.
  * One package per use case duplicates shared models, or makes use-case packages depend on each other. Do not use it either.
  * Inside one business package, keep the layers as files: `model` (rules), `use_case` (flow), `repository` (interface).
* **Dependency direction: inward only.** The inner area defines interfaces; the outer area implements them (Dependency Inversion). Inner code never imports an outer implementation.
* A new end-to-end feature may touch both inner and outer areas. This is normal. The goal: core business code stays in one place, and never mixes with other businesses or with adapters.

**An example in Python:**

```text
app/
  application/                  # inner: grouped by business module
    account/
      model.py                  #   Account + transfer/freeze rules
      use_case.py               #   transfer + freeze use cases
      repository.py             #   AccountRepository interface
    points/
      model.py                  #   Points + business rules
      use_case.py               #   points use cases
      repository.py             #   PointsRepository interface
    coupon/
      model.py                  #   Coupon + business rules
      use_case.py               #   coupon use cases
      repository.py             #   CouponRepository interface
    notify/
      model.py                  #   Notification + business rules
      use_case.py               #   notification use cases
      repository.py             #   NotificationRepository interface
  adapter/                      # outer: technology implementations
    web.py                      #   HTTP/API entry points
    sqlite.py                   #   SQLite repository implementations
    postgres.py                 #   PostgreSQL repository implementations
  adapter -> application        # dependency points inward only
```

**Why:** Make architectural decisions explicit, verifiable, and resistant to ad hoc implementation, unnecessary pattern overuse, and directory structures that hide the architecture. Organize by business cohesion and reason for change, not by technical category alone.

## Rich Domain Models

The `model` file owns the state and every rule guarding it: private fields, behavior methods (`account.transfer(amount)`, `coupon.redeem(order)`), and constructors/factories that keep invalid states unrepresentable.

A use case orchestrates: load → call model methods → persist, plus I/O and transaction coordination. When a use case grows a business `if`, that branch moves onto the model.

**Why:** Each rule gets one place to read and change, and every use case inheriting the entity inherits its invariant.

## Task Runners, Not `scripts/`

Put every task—lint, test, build, migrate, release—in the language's makefile-like task runner: `package.json` `scripts`, a `Makefile`, `pyproject.toml` `[project.scripts]` or `nox`, `cargo` aliases or an `xtask` crate, Gradle tasks, the `dotnet` CLI. When a task needs real logic, the logic lives in the codebase (inner or adapter, as above); the target only invokes it.

A `scripts/` directory is not that place. It collects unowned, untyped glue that bypasses the project's toolchain and hides tasks from the one place developers and agents look.

**Why:** The language-native task runner is a single discoverable entry point that stays typed and linted and never drifts from the toolchain it invokes.
