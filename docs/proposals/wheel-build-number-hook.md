# A hook for the numeric wheel build tag

- Author: Shanmukh Pawan
- Created: 2026-12-02

## What

This enhancement proposes a new configurable hook, `wheels.build_number_hook`.
The hook supplies the numeric part of the build tag for a wheel built from
source. If a project does not configure the hook, Fromager uses the changelog.

## Why

The hook lets each project decide how to assign build numbers. A project can
keep a list of package versions to build and record the build number next to
each version.

For example, a project fixes a patch for `example-pkg`. It updates the build
number next to version `1.2.0` in the list.

```diff
- "1.2.0": 1
+ "1.2.0": 2
```

The hook would return `2` for `example-pkg` version `1.2.0`. With no suffix,
Fromager would name the wheel `example_pkg-1.2.0-2-py3-none-any.whl`.

## How

The global `settings.yaml` names one importable callable. This follows the
configuration pattern of the [wheel build tag suffix hook](wheel-build-tag-hook.md).

```yaml
wheels:
  build_number_hook: "myproject.hooks:build_number_hook"
```

### Hook contract

```python
from packaging.requirements import Requirement
from packaging.version import Version

from fromager.context import WorkContext


def build_number_hook(
    *,
    ctx: WorkContext,
    req: Requirement,
    version: Version,
) -> int: ...
```

- `ctx` is the Fromager work context. It provides access to the active variant
  and package settings.
- `req` is the package requirement. Use `req.name` to get the package name.
- `version` is the resolved public version, with any local version label removed.

The hook returns a nonnegative integer. It must return the same build number
for the same package, version, variant, and configuration. The hook must work
before a wheel exists.

The project that supplies the hook checks build numbers in CI before the build
starts. When a wheel changes, the project must assign a new build number. That
number must be higher than every number previously published for the same
package version and wheel configuration. This rule also applies when the
project reverts a change.

Fromager uses the build number to stamp source wheels. It also uses the build
number to compute the expected tag for cache lookup, including bootstrap's
local filename search. The existing suffix hook supplies any suffix. Each
cache path applies its current matching rules.

Fromager keeps the publisher's build tag on prebuilt wheels.
