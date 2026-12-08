# Customizing parts of the package build process

Fromager support customizing most aspects of the build process,
including acquiring the source, applying local patches, passing
arguments to the build, and providing a custom build command.

## Package name

(canonical-distribution-names)=

Fromager normalizes a package name into one of two forms. Settings files,
patch directories, and override plugins use the *override name*. All other
places use the normalized, *canonical name*.

```python
import re


def canonicalize_name(name: str) -> NormalizedName:
    return re.sub(r"[-_.]+", "-", name).lower()


def override_name(name: str | NormalizedName) -> str:
    return canonicalize_name(name).replace("-", "_")
```

See PyPA spec for package
[names and normalization](https://packaging.python.org/en/latest/specifications/name-normalization/)
for more information.

## Variants

It is frequently necessary to build the same packages in different
ways, especially for binary wheels with code compiled for different
operating systems or hardware architectures. In fromager, the sets of
build configuration options for each scenario is called a "variant".

The default variant is `cpu`, to differentiate from variants for
hardware accelerators.

A variant name can be any string, but since the variant name shows up
in filesystem paths it is often easier to avoid including whitespace.

Set the variant using the `--variant` command line option or the
`FROMAGER_VARIANT` environment variable (for ease of use in
containers).

## Customizations using using package-specific settings files (`$name.yaml`)

Package settings are read from their own file in the directory specified with
`--settings-dir`. Files should be named using the canonicalized form of the
package name with the suffix `.yaml`, e.g. `torch.yaml` or
`llama_cpp_python.yaml`. Files are read in lexicographical order.

### Example config

```shell
fromager --settings-dir=overrides/settings ...
```

```yaml
# overrides/settings/torch.yaml
download_source:
    url: "https://github.com/pytorch/pytorch/releases/download/v${version}/pytorch-v${version}.tar.gz"
    destination_filename: "${canonicalized_name}-${version}.tar.gz"
resolver_dist:
    sdist_server_url: "https://pypi.org/simple"
    include_wheels: true
    include_sdists: false
git_options:
    submodules: true  # Clone all submodules for git-based source providers
build_dir: directory name relative to sdist directory, defaults to an empty string, which means to use the sdist directory
env:
    USE_FFMPEG: "0"
    USE_LEVELDB: "0"
    USE_LMDB: "1"
variants:
    cpu:
        env:
            OPENBLAS_NUM_THREADS: "1"
    gaudi:
        # use pre-built binary wheels from a custom index for this variant
        pre_built: true
        wheel_server_url: https://internal.pypi.example/simple
```

### Download source

To use predefined urls to download sources from, instead of overriding
the entire `download_source` function, a mapping of package to download
source url can be provided directly in settings.yaml. Optionally the
downloaded sdist can be renamed. Both the url and the destination filename
support templating. The only supported template variable are:

- `version` - it is replaced by the resolved version of the package
- `canonicalized_name` - it is replaced by the canonicalized name of the
  package specified in the requirement, specifically it applies `canonicalize_name(req.nam)`

### Resolver dist

The source distribution index server used by the package resolver can
be overridden for a particular package. The resolver can also be told
to whether include wheels or sdist sources while trying to resolve
the package. Templating is not supported here.

### Git submodules

When using a git-based source provider (e.g. `pypi-git`, `github-tag-git`),
you can configure git submodule handling using the `git_options` settings.
This is useful for packages that depend on external libraries included as
git submodules.

#### Enabling all submodules

To clone all submodules recursively when building a package from a git repository:

```yaml
# overrides/settings/my_package.yaml
git_options:
  submodules: true
```

#### Cloning specific submodule paths

To clone only specific submodule paths, which can be more efficient for large
repositories with many submodules:

```yaml
# overrides/settings/my_package.yaml
git_options:
  submodule_paths:
    - "vendor/lib1"
    - "external/dependency"
    - "third-party/openssl"
```

#### Combining both settings

When both `submodules` and `submodule_paths` are configured, the
`submodule_paths` setting takes precedence, and only the specified paths
will be cloned:

```yaml
# overrides/settings/my_package.yaml
git_options:
  submodules: true          # This will be ignored
  submodule_paths:          # Only these paths will be cloned
    - "vendor/lib1"
    - "vendor/lib2"
```

### Build directory

A `build_dir` field can also be defined to indicate to fromager where the
package should be build relative to the sdist root directory.

### Variant pre-built flag

If the `pre_built` field is set for a variant, then fromager pulls and resolves binary
wheels specified in the field from local wheels server spun up by fromager
followed by upstream package servers instead of rebuilding the package from source.
If an alternate package index is provided in the settings then that is the only
index used.

When downloading a prebuilt wheel by hand, make sure that the wheel is
placed in the `<path to wheels-repo directory>/prebuilt` directory so that it is
picked up by fromager and it doesn't try to download it again. Note that this won't
result in fromager resolving the package using this downloaded wheel. If you want to
make fromager consider this downloaded wheel during resolution as well then place the
prebuilt wheel in the `<path to wheels-repo directory>/downloads` directory. This will
ensure that the local index spun up by fromager picks up the downloaded wheel.

### Build environment variables

Most python packages with configurable builds use environment variables to pass
build parameters. The environment variables set when `fromager` runs are passed
to the build process for each wheel. Sometimes this does not provide sufficient
opportunity for customization, so `fromager` also supports setting build
variables for each package.

The most common reason for passing different environment variables is to support
different build variants, such as to enable different hardware accelerators.
The env vars are defined in the `env` mapping of a variant. Values must be
strings. Values like `1` must be quoted as `"1"`.

Settings common to all variants of a given package can be placed in the the
top-level `env` mapping. Variant env vars override global env vars.

Environment files support simple parameter expansions `$NAME` and
`${NAME}` as well as default values `${NAME:-}` (empty string) and
`${NAME:-somedefault}`. Values are taken from previous lines, then global env
map, and finally process environment. Sub shell expression `$(cmd)` and
extended parameter expansions like `${NAME:+alternative}` are not
implemented. A literal `$` must be quoted as `$$`.

```{versionchanged} 0.32.0

Added support for default value syntax `${NAME:-}`.
```

```{versionchanged} 0.76.0

Added the `${__version__}` template variable.
```

#### The `__version__` variable

When fromager resolves the version of a package it injects the version
string into the template environment as `__version__`. You can
reference it in env values with `${__version__}`.

##### Fixing setuptools-scm / flit_scm builds

Packages that use `setuptools-scm` or `flit_scm` for version detection fail
when built from source archives without `.git` metadata. The build backend
raises a `LookupError` during import because it cannot determine the version.

Setting `SETUPTOOLS_SCM_PRETEND_VERSION_FOR_{DIST_NAME}` tells
setuptools-scm to use the provided version instead of reading from SCM.
This is checked before any `.git` or `PKG-INFO` lookup, so the error is
avoided entirely.

Use the **per-package** form with the distribution name normalized to
uppercase with hyphens, dots, and underscores replaced by a single `_`
(adapted [PEP 503](https://peps.python.org/pep-0503/) semantics). For
example, for a package named `foo`:

```yaml
env:
    SETUPTOOLS_SCM_PRETEND_VERSION_FOR_FOO: "${__version__}"
```

The per-package form is
[preferred by setuptools-scm](https://setuptools-scm.readthedocs.io/en/latest/config/)
over the generic `SETUPTOOLS_SCM_PRETEND_VERSION`, which can leak into
other setuptools-scm packages in the same build environment.

This is simpler than writing a custom `prepare_source` plugin override
to inject version metadata.

##### Availability

`__version__` is set for `build_sdist`, `build_wheel`, and all
dependency hooks (`get_build_backend_dependencies`,
`get_build_sdist_dependencies`, etc.) that run *after* version
resolution.

It is **not** available during the `resolve` phase itself — the
version has not yet been determined.

If your env var is used in a phase where the version might be
unknown, add a fallback default so the substitution does not fail:

```yaml
env:
    # safe — falls back to empty string when version is not yet known
    MY_VAR: "${__version__:-}"
```

Without the fallback, a bare `${__version__}` raises an error when
the version is unavailable.

##### Examples

```yaml
env:
    # fix setuptools-scm builds from source archives (use per-package form)
    SETUPTOOLS_SCM_PRETEND_VERSION_FOR_FOO: "${__version__}"
    # use the resolved package version in a download URL
    LIB_URL: "https://github.com/org/lib/archive/v${__version__}.tar.gz"
    # safe for git-URL bootstrapping where version may not yet be known
    OPTIONAL_URL: "https://example.com/lib-${__version__:-latest}.tar.gz"
    # pre-pend '/global/bin' to PATH
    PATH: "/global/bin:$PATH"
    # default CFLAGS to empty string and append " -g"
    CFLAGS: "${CFLAGS:-} -g"
variants:
    cpu:
        env:
            # The cpu variant has 'PATH=/cpu/bin:/global/bin:$PATH`
            PATH: "/cpu/bin:$PATH"
```

## Patching source

The `--patches-dir` command line argument specifies a directory containing
patches to be applied after the source code is in place and before evaluating
any further dependencies or building the project. The default directory is
`overrides/patches`.

Patch files should be placed in a subdirectory matching the source directory
name and use the suffix `.patch`. The filenames are sorted lexicographically
by their base name, so any text between the prefix and extension can be used
to ensure the patches are applied in a specific order. Patch can be
version-specific or versionless, apply to all variants, or apply to a single
variant.

Patches are applied by running `patch -p1 filename` while inside the root of the
source tree.

```console
$ tree overrides/patches/
overrides/patches/
├── test_pkg
│   ├── 010-unversioned.patch
│   └── cpu
│       └── 004-cpu.patch
└── test_pkg-1.0.2
    ├── 001-somepatch.patch
    ├── 002-otherpatch.patch
    ├── cpu
    │   └── 005-cpuver.patch
    └── rocm
        └── 005-rocmver.patch
```

For package `test-pkg`, version `1.0.2`, and variant `cpu`, Fromager would apply:

1. `001-somepatch.patch`
2. `002-otherpatch.patch`
3. `004-cpu.patch`
4. `005-cpuver.patch`
5. `010-unversioned.patch`

For version `1.0.3` and variant `rocm`, Fromager would only apply
`010-unversioned.patch`.

```{versionchanged} 0.33.0

Added support for variant-specific patches.
```

```{versionchanged} 0.54.0

Fromager ignores local version suffix of a package to determinate the
version-specific patch directories, e.g. version `1.0.3+local.suffix`
becomes `1.0.3`.
```

## `project_override` section

The `project_override` configures the `pyproject.toml` auto-fixer. It can
automatically create a missing `pyproject.toml` or modify an existing file.
Packages are matched by canonical name.

- `remove_build_requires` is a list of package names. Any build requirement
  in the list is removed
- `update_build_requires` a list of requirement specifiers. Existing specs
  are replaced and missing specs are added. The option can be used to add,
  remove, or change a version constraint.

```yaml
project_override:
    remove_build_requires:
        - cmake
    update_build_requires:
        - setuptools>=68.0.0
        - torch
        - triton
```

Incoming `pyproject.toml`:

```yaml
[build-system]
requires = ["cmake", "setuptools>48.0", "torch>=2.3.0"]
```

Output:

```yaml
[build-system]
requires = ["setuptools>=68.0.0", "torch", "triton"]
```

## Override plugins

Override plugins are documented in [the reference guide](reference/hooks.rst).

## Canonical distribution names

The Python packaging ecosystem is flexible in how the source
distribution, wheel, and python package names are represented in
filenames and requirements specifications. To standardize and ensure
that build customizations are recognized correctly, we always use a
canonical version of the name, computed using
`packaging.utils.canonicalize_name()` and then replacing hyphens (`-`)
with underscores (`_`). For convenience, the `canonicalize`
command will print the correct form of a name.

```console
$ tox -e cli -- canonicalize flit-core
flit_core
```

## Global settings

Global settings are configured in the `settings.yaml` file passed via the
`--settings-file` flag. These settings apply to all packages being built.

### Wheel build tag hook

```{versionadded} 0.99.0
```

The `build_tag_hook` is a configuration option that allows you to customize
wheel filenames by appending configuration-specific suffixes to the build tag.
This is useful for creating unique, deterministic filenames that reflect the
build configuration and distinguish wheels built for different variants.

Process hooks register multiple event callbacks through entry points.
`build_tag_hook` selects one callable in `settings.yaml` because Fromager
uses its return value when building wheels and checking the cache.

Configure the hook in your global `settings.yaml`:

```yaml
wheels:
  build_tag_hook: "myproject.hooks:build_tag_hook"
```

The module must be importable by the Python environment running Fromager.

The hook function receives keyword-only arguments and returns a sequence of
suffix segments (strings) to append to the wheel build tag:

```python
from typing import Sequence

from packaging.requirements import Requirement
from packaging.tags import Tag
from packaging.version import Version

from fromager import context


def build_tag_hook(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    version: Version,
    wheel_tags: frozenset[Tag],
) -> Sequence[str]:
    """Return a valid suffix for each configured variant."""
    suffixes = {"cpu": "cpu", "cuda-13": "cuda13"}
    return [suffixes[ctx.variant]]
```

Fromager joins segments in order with `_`. If the changelog build tag is `2`,
returning `["cuda13", "torch2.10"]` produces `2_cuda13_torch2.10`.

**Important notes:**

- The hook runs when the changelog or the build number hook supplies a base tag.
  This includes an explicit zero from the build number hook. Fromager skips the
  suffix hook for prebuilt wheels.
- Return a sequence of strings, not a single string or bytes object. Each
  segment must be non-empty and contain only ASCII letters, digits, or dots.
  Map variant names with other characters to distinct valid segments.
- The hook must be deterministic and independent of wheel contents, build
  environment, or ELF metadata, so that fresh builds and cache lookups
  produce identical tags.
- Use `wheel_tags` only to distinguish pure wheels from platform wheels.
  The hook must return identical results across architectures for the same
  configured variant.
- Installers do not use build tags to select a variant. Keep incompatible
  variants in separate package indexes.

### Build number hook

```{versionadded} 0.107.0
```

The `build_number_hook` supplies the numeric part of the build tag for source
wheels. If you do not configure this hook, Fromager derives the number from
the changelog.

```yaml
wheels:
  build_number_hook: "myproject.hooks:build_number_hook"
```

Use an importable callable with this signature.

```python
from packaging.requirements import Requirement
from packaging.version import Version

from fromager.context import WorkContext


def build_number_hook(
    *, ctx: WorkContext, req: Requirement, version: Version
) -> int: ...
```

The hook returns a nonnegative integer. The `version` argument is the resolved
public version without any local version label. Use `req.name` for the package
name and `ctx.variant` for the active variant.

The hook must return the same number for the same package, version, variant,
and configuration. Fromager uses it when stamping source wheels and checking
the cache, so the hook must work before a wheel exists. The project that
supplies the hook checks its build numbers in CI before it starts a build.

## Process hooks

Fromager supports plugging in Python hooks to be run after build events.

### post_build

The `post_build` hook runs after a wheel is successfully built and can be used
to publish that wheel to a package index or take other post-build actions.

NOTE: The hook is not run for prebuilt wheels.

Configure a `post_build` hook in your `pyproject.toml` like this:

```toml
[project.entry-points."fromager.hooks"]
post_build = "package_plugins.module:function"
```

The input arguments to the `post_build` hook are the `WorkContext`,
`Requirement` being built, the distribution name and version, and the sdist and
wheel filenames.

NOTE: The files should not be renamed or moved.

```python
def post_build(
    ctx: context.WorkContext,
    req: Requirement,
    dist_name: str,
    dist_version: str,
    sdist_filename: pathlib.Path,
    wheel_filename: pathlib.Path,
):
    logger.info(
        f"{req.name}: running post build hook for {sdist_filename} and {wheel_filename}"
    )
```

### prebuilt_wheel

The `prebuilt_wheel` hook runs after a prebuilt wheel has been downloaded and
can be used to publish that wheel to a package index or take other post-build
actions.

Configure a `prebuilt_wheel` hook in your `pyproject.toml` like this:

```toml
[project.entry-points."fromager.hooks"]
prebuilt_wheel = "package_plugins.module:function"
```

The input arguments to the `prebuilt_build` hook are the `WorkContext`,
`Requirement` being built, the distribution name and version, and the wheel
filename.

NOTE: The files should not be renamed or moved.

```python
def prebuilt_wheel(
    ctx: context.WorkContext,
    req: Requirement,
    dist_name: str,
    dist_version: str,
    wheel_filename: pathlib.Path,
):
    logger.info(f"{req.name}: running prebuilt wheel hook for {wheel_filename}")
```

### post_bootstrap

The `post_bootstrap` hook runs after a package is bootstrapped, before its
installation dependencies are bootstrapped. It can be used to perform validation
checks for the sdist and wheel that results from the bootstrap operation.

Configure a `post_bootstrap` hook in your `pyproject.toml` like this:

```toml
[project.entry-points."fromager.hooks"]
post_bootstrap = "package_plugins.module:function"
```

The input arguments to the `post_bootstrap` hook are the `WorkContext`,
`Requirement` being built, the distribution name and version, and the sdist and
wheel filenames.

NOTE: The files should not be renamed or moved.

NOTE: The `sdist_filename` argument can be None if the wheel is pre-built and
the `wheel_filename` argument can be None if bootstrapping is running in
sdist-only mode.

```python
def post_bootstrap(
    ctx: context.WorkContext,
    req: Requirement,
    dist_name: str,
    dist_version: str,
    sdist_filename: pathlib.Path | None,
    wheel_filename: pathlib.Path | None,
):
    logger.info(
        f"{req.name}: running post bootstrap hook for {sdist_filename} and {wheel_filename}"
    )
```

## Custom CLI (command line interface) commands

Fromager's CLI can be extended with additional commands with entry point
group `fromager.cli`. The entry point value must return a valid `click`
command or command group. The name must match the command name.

```yaml
# pyproject.toml
[project.entry-points."fromager.cli"]
mycommand = "mypackage.module:mycommand"
```

```python
# mypackage/module.py
import click
from fromager import context


@click.command()
@click.argument("example")
@click.pass_obj
def mycommand(
    wkctx: context.WorkContext,
    example: str,
) -> None: ...
```

## See Also

**Reference Documentation:**

- [Configuration Reference](reference/config-reference.rst) - Complete settings schema
- [Hooks Reference](reference/hooks.rst) - Override plugin documentation
- [CLI Reference](reference/cli.rst) - Command-line options

**How-To Guides:**

- [Override pyproject.toml](how-tos/pyproject-overrides.rst) - Modify build configuration
- [Multiple Versions](how-tos/multiple-versions.rst) - Handle version conflicts

**Concepts:**

- [Bootstrap vs Build](concepts/bootstrap-vs-build.rst) - Understand build modes
- [Dependencies](concepts/dependencies.rst) - Dependency types and resolution
