# Offline wheel builds from prepared artifacts

- Author: Sean Pryor
- Created: 2026-10-04
- Status: Approved

## What

Add an opt-in `--offline` mode to `build-parallel`. It consumes a dependency
graph and the prepared artifacts from an earlier bootstrap run to build wheels
without repeating source acquisition or source-preparation work.

## Why

Preparing source distributions and their build environments can require network
access and package-specific hooks. Repeating those steps in every wheel-build
environment adds work and prevents builds from running in environments with no
network access.

Bootstrap already produces the graph and working files needed to separate
preparation from wheel building. An offline build mode lets operators prepare
those inputs once, then reuse them in a restricted build environment.

Separating preparation from building is the intended split between bootstrap
and the build commands
([#995](https://github.com/python-wheel-build/fromager/issues/995)); the
build steps doing any preparation work at all is leftover coupling. The mode
is opt-in to preserve the existing one-step behavior, but it is meant to
become the default, and eventually the only, behavior of the build commands.

## Goals

- Reuse an existing dependency graph, prepared source tree, build metadata,
  source distribution, and build environment.
- Reuse local wheels for packages that are already built or configured as
  pre-built.
- Skip `download_source`, `prepare_source`, `prepare_build_environment`, and
  `build_sdist` when `--offline` is enabled.
- Fail with a package-specific error when a required local artifact is missing,
  without falling back to a remote server.
- Preserve dependency ordering and the normal wheel-building outputs.

## Non-goals

- Creating or exporting a portable bootstrap bundle. This proposal covers
  consuming an existing prepared workspace.
- Resolving package versions or regenerating the dependency graph during the
  offline build.
- Guaranteeing that arbitrary package build scripts cannot access the
  network. Network isolation remains a property of the build environment.
- Defining artifact digests, provenance, or a cross-host transfer format.
- Applying offline mode to the other subcommands. To keep the scope bounded,
  this proposal adds `--offline` to `build-parallel` only.
- Giving `bootstrap-parallel` an offline mode. That command always runs its
  bootstrap phase, which needs network access, so `--offline` applies only to
  the standalone `build-parallel` command.

## Related issues

This proposal is partial work toward
[#995](https://github.com/python-wheel-build/fromager/issues/995) and
[#797](https://github.com/python-wheel-build/fromager/issues/797), the
broader goal of fully separating dependency discovery from building, and
does not close either issue.

- **Two-stage build** ([#995](https://github.com/python-wheel-build/fromager/issues/995),
  [#797](https://github.com/python-wheel-build/fromager/issues/797)):
  offline mode gives the build commands a way to avoid preparation work,
  but they still perform that work by default, and neither a dedicated
  `prepare` command nor a defined transferable workspace layout is part
  of this proposal.
- **Discovery fallback** ([#996](https://github.com/python-wheel-build/fromager/issues/996)):
  offline mode never reaches the fallback to PEP 517 discovery hooks
  because it reuses the prepared build environments. Eliminating that
  fallback for online builds remains open.
- **Sdist as build input** ([#1311](https://github.com/python-wheel-build/fromager/issues/1311),
  [#696](https://github.com/python-wheel-build/fromager/issues/696)):
  offline mode keeps building from the retained source tree, with the
  prepared sdist as a required artifact. The expectation that every
  package is buildable from its own sdist relies on the packaging best
  practices described in #696. Building the wheel from the unpacked
  downstream sdist instead remains follow-up work; the workspace already
  retains the sdist either way.
- **Git source resolvers** ([#1205](https://github.com/python-wheel-build/fromager/issues/1205),
  [#1206](https://github.com/python-wheel-build/fromager/issues/1206)):
  offline mode depends on bootstrap producing source trees and sdists for
  packages using the git-clone source resolvers. That support landed in
  [#1414](https://github.com/python-wheel-build/fromager/pull/1414).
  Offline mode does not change how sources are prepared.
- **Build-tag acceptance** ([#1360](https://github.com/python-wheel-build/fromager/issues/1360)):
  offline mode applies the same wheel acceptance rules as an online
  build, so it takes no position on what those rules should be.
  Consolidating them remains follow-up work.

## How

A workflow prepares a package graph and workspace by running
`fromager --no-cleanup bootstrap --sdist-only`, then runs
`build-parallel --offline` against that graph and workspace. For each graph
node, Fromager reuses a suitable local wheel when available. Otherwise, it
builds the wheel from the prepared source tree using the existing build
environment. Packages configured as pre-built require a local pre-built
wheel. Packages whose wheels were already built during preparation, such as
build requirements, are satisfied from the local wheel repository.

Every package is expected to be buildable from its own sdist; a package that
cannot be is a packaging bug. Offline mode reuses the prepared source tree to
avoid repeating the preparation work, and the prepared sdist remains a
required artifact for each package built from source.

Offline mode skips the four source and environment preparation phases listed
above and does not use external source or wheel servers. Passing
`--cache-wheel-server-url` or `--build-wheel-server-url` together with
`--offline` is an error: the flags name servers the offline build never
consults, and rejecting them fails fast instead of silently ignoring them.
The offline build still runs the wheel build and its applicable post-build
hooks. The workspace therefore needs to contain the prepared source,
metadata, source distribution, and build environment for each package that
must be built from source.

Like an online build, the offline build removes each package's source tree
and build environment once its wheel is built. A rerun after a mid-run
failure still works, because completed packages are satisfied by their
built wheels, but rebuilding a completed package (with `--force`, or after
a build-tag change in the settings) requires its prepared source. Pass
`--no-cleanup` to keep the workspace intact for those rebuilds.

The graph and workspace should come from the same preparation run and build
context. Fromager checks package and version metadata where available and
stops with a clear error if a required artifact is missing or inconsistent; it
does not retry the skipped preparation steps online.

The prepared sdist for a node is located by its expected filename, including
any package naming hooks, falling back to the expected name and version
under common sdist naming conventions. The prepared source tree is
validated against its build metadata. Sdist filenames carry no build tag,
so prepared sdists from different runs with the same name and version are
not distinguished from each other; verifying content digests is a non-goal.

## Preparing the workspace

The preparation run is `fromager --no-cleanup bootstrap --sdist-only`,
started from a clean output directory so that the offline inputs are exactly
what the preparation produces and nothing depends on leftover state. Both
options are required:

- `--sdist-only` prepares sdists and build environments without building the
  remaining wheels, so there is work left for the offline build.
- `--no-cleanup` keeps the prepared source trees and build environments in
  the work directory. By default Fromager removes each package's source tree
  and build environment after its build completes. A workspace prepared
  without
  `--no-cleanup` has no source trees to reuse, so every from-source package
  fails with an "offline mode requires prepared source" error.

The preparation run and the offline build are coupled in four ways:

- **Package settings.** Expected wheel build tags are computed from the
  package settings changelogs and hooks in both phases, so both phases must
  use the same settings directory and overrides. A local wheel whose build
  tag no longer matches the settings is ignored, and the build then fails if
  no prepared source exists for the package.
- **Build variant.** Package settings, including pre-built configuration,
  build tags, and patches, are resolved per variant, so the offline build
  must use the same `--variant` as the preparation run. A package that is
  pre-built for the preparation variant is a from-source package under a
  different variant, with no prepared source tree to build from.
- **Constraints.** Version resolution happens during preparation and the
  resolved versions are recorded in the graph, so the offline build does not
  need constraints and does not consult them. Fromager reads every
  `--constraints-file` argument, including remote URLs, when it starts and
  before any command runs, so the offline invocation must reference local
  files only, or pass no constraints at all.
- **Build image.** Build environment directory names embed the interpreter
  version, and the `python` inside each environment is a symlink to the base
  interpreter that created it. The offline build must run in the same build
  image (or an image with the same interpreter at the same path) as the
  preparation run. Keep the workspace at the same absolute path in both
  phases, because tools installed in the build environments embed that path
  in their shebangs. The offline phase also invokes the `uv` and `wheel`
  command line tools.

## Limitations

`--offline` prevents Fromager from fetching sources, preparing them, creating
build environments, or building source distributions during `build-parallel`.
It does not prevent a package's wheel-build hook or build tool from attempting
network access. Plugin hooks and package build tools can invoke commands that
bypass Fromager's network-isolation wrapper (Fromager itself disables it for
git operations and Rust vendoring), and tools such as Bazel may fetch
dependencies during the wheel build. These packages are unsupported by
their nature as packages that require network access during the build.

Settings hooks also run in offline mode. The build tag and build number hooks
are invoked whenever the expected wheel build tag is computed, during the
wheel-reuse check as well as the build itself, so they must work without
network access. A hook that reaches the network makes its package unbuildable
offline, the same way as a package that requires network access during the
build.

The offline build does not consult remote wheel caches or package indexes.
Each graph node is checked against the local wheel repositories, the
downloads and pre-built directories, to decide whether it needs to be built.
Offline mode reads those directories directly and does not start the local
wheel server, so wheel reuse needs no networking, not even loopback.
Wheels built by Fromager are reused when their build tag matches the
expected tag, as in an online build, while pre-built packages are reused
from the local wheel repositories instead of their configured wheel server.
A wheel that exists only remotely, including in the index the built wheels
will be published to, can only be reused by populating the local wheel
repository during preparation.

Offline mode does not invoke the package hooks for the phases it skips
(source download and preparation, build environment setup, and sdist
building). The `build_wheel` hook and the prebuilt-wheel and post-build hooks
still run. The plugin interface for distinguishing bootstrap behavior from
build behavior is unchanged.

## Example

```bash
# Preparation, with network access: resolves versions, prepares sdists,
# source trees, and build environments.
fromager --no-cleanup bootstrap --sdist-only 'stevedore==5.2.0'

# Offline wheel build: no external network access required. --no-cleanup
# keeps the prepared workspace intact for rebuilds.
fromager --no-cleanup build-parallel --offline work-dir/graph.json
```
