import concurrent.futures
import contextlib
import dataclasses
import datetime
import json
import logging
import pathlib
import sys
import threading
import typing
from urllib.parse import urlparse

import click
import rich
import rich.box
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version
from rich.table import Table
from rich.text import Text

from fromager import (
    build_environment,
    clickext,
    context,
    dependency_graph,
    downloads,
    hooks,
    metrics,
    overrides,
    progress,
    read,
    server,
    sources,
    wheels,
)

from ..log import VERBOSE_LOG_FMT, ThreadLogFilter, req_ctxvar_context
from .build_order import check_source_providers

logger = logging.getLogger(__name__)

DependencyNodeList = list[dependency_graph.DependencyNode]


@dataclasses.dataclass(order=True, frozen=True)
class BuildSequenceEntry:
    # compare, hash, and sort by name and version
    name: str
    version: Version
    prebuilt: bool = dataclasses.field(compare=False)
    download_url: str = dataclasses.field(compare=False)
    wheel_filename: pathlib.Path = dataclasses.field(compare=False)
    skipped: bool = dataclasses.field(default=False, compare=False)

    @staticmethod
    def dict_factory(x: list[tuple[str, typing.Any]]) -> dict[str, typing.Any]:
        return {
            k: str(v) if isinstance(v, pathlib.Path | Version) else v for (k, v) in x
        }


type BuildSequenceEntryFuture = concurrent.futures.Future[BuildSequenceEntry]
type DependencyNodeSet = set[dependency_graph.DependencyNode]


@click.command()
@click.option(
    "--wheel-server-url",
    default="",
    type=str,
    help="URL for the wheel server for builds",
)
@click.argument("dist_name")
@click.argument("dist_version", type=clickext.PackageVersion())
@click.argument("sdist_server_url")
@click.pass_obj
def build(
    wkctx: context.WorkContext,
    wheel_server_url: str,
    dist_name: str,
    dist_version: Version,
    sdist_server_url: str,
) -> None:
    """Build a single version of a single wheel

    DIST_NAME is the name of a distribution

    DIST_VERSION is the version to process

    SDIST_SERVER_URL is the URL for a PyPI-compatible package index hosting sdists

    1. Downloads the source distribution.

    2. Unpacks it and prepares the source via patching, vendoring rust
       dependencies, etc.

    3. Prepares a build environment with the build dependencies.

    4. Builds the wheel.

    Refer to the 'step' commands for scripting these stages
    separately.

    """
    wkctx.wheel_server_url = wheel_server_url
    server.start_wheel_server(wkctx)
    req = Requirement(f"{dist_name}=={dist_version}")
    with req_ctxvar_context(req, dist_version):
        # We have to resolve the source here to get a
        # source_url. Other build modes use data computed from a
        # bootstrap job where that URL is saved in the build
        # instruction file passed to build-sequence or build-parallel.
        source_url, version = sources.resolve_source(
            ctx=wkctx,
            req=req,
            sdist_server_url=sdist_server_url,
        )
        entry = _build(
            wkctx=wkctx,
            resolved_version=version,
            req=req,
            source_download_url=source_url,
            force=True,
            cache_wheel_server_url=None,
        )
    print(entry.wheel_filename)


build._fromager_show_build_settings = True  # type: ignore


@click.command()
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help="rebuild wheels even if they have already been built",
)
@click.option(
    "-c",
    "--cache-wheel-server-url",
    "cache_wheel_server_url",
    help="url to a wheel server from where fromager can check if it had already built the wheel",
)
@click.argument("build_order_file")
@click.pass_obj
def build_sequence(
    wkctx: context.WorkContext,
    build_order_file: str,
    force: bool,
    cache_wheel_server_url: str | None,
) -> None:
    """Build a sequence of wheels in order

    BUILD_ORDER_FILE is the build-order.json files to build

    SDIST_SERVER_URL is the URL for a PyPI-compatible package index hosting sdists

    Performs the equivalent of the 'build' command for each item in
    the build order file.

    """
    server.start_wheel_server(wkctx)

    if force:
        logger.info(
            "rebuilding all wheels even if they exist in "
            f"{wkctx.wheel_server_url=}, {cache_wheel_server_url=}"
        )
    else:
        logger.info(
            "skipping builds for versions of packages available at "
            f"{wkctx.wheel_server_url=}, {cache_wheel_server_url=}"
        )

    entries: list[BuildSequenceEntry] = []

    logger.info("reading build order from %s", build_order_file)
    with read.open_file_or_url(build_order_file) as f:
        build_order = json.load(f)
    # Check provider consistency for every entry, including prebuilt wheels.
    check_source_providers(wkctx, build_order)
    for entry in progress.progress(build_order):
        dist_name = entry["dist"]
        resolved_version = Version(entry["version"])
        source_download_url = entry["source_url"]

        req = Requirement(f"{dist_name}=={resolved_version}")

        with req_ctxvar_context(req, resolved_version):
            logger.info("building %s", resolved_version)
            entry = _build(
                wkctx=wkctx,
                resolved_version=resolved_version,
                req=req,
                source_download_url=source_download_url,
                force=force,
                cache_wheel_server_url=cache_wheel_server_url,
            )
            if entry.prebuilt:
                logger.info("downloaded prebuilt wheel %s", entry.wheel_filename.name)
            elif entry.skipped:
                logger.info(
                    "skipping building wheel since %s already exists",
                    entry.wheel_filename.name,
                )
            else:
                logger.info("built %s", entry.wheel_filename.name)

            entries.append(entry)

    metrics.summarize(wkctx, "Building")

    _summary(wkctx, entries)


build_sequence._fromager_show_build_settings = True  # type: ignore


def _summary(ctx: context.WorkContext, entries: list[BuildSequenceEntry]) -> None:
    output: list[typing.Any] = []
    now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%SZ")
    output.append(Text(f"Build sequence summary {now}\n"))

    built_entries = [e for e in entries if not e.skipped and not e.prebuilt]
    if built_entries:
        output.append(
            _create_table(
                built_entries,
                title="New builds",
                box=rich.box.MARKDOWN,
                title_justify="left",
            )
        )
    else:
        output.append(Text("No new builds\n"))

    prebuilt_entries = [e for e in entries if e.prebuilt]
    if prebuilt_entries:
        output.append(
            _create_table(
                prebuilt_entries,
                title="Prebuilt wheels",
                box=rich.box.MARKDOWN,
                title_justify="left",
            )
        )
    else:
        output.append(Text("No pre-built wheels\n"))

    skipped_entries = [e for e in entries if e.skipped and not e.prebuilt]
    if skipped_entries:
        output.append(
            _create_table(
                skipped_entries,
                title="Skipped existing builds",
                box=rich.box.MARKDOWN,
                title_justify="left",
            )
        )
    else:
        output.append(Text("No skipped builds\n"))

    console = rich.get_console()
    console.print(*output, sep="\n\n")

    with open(ctx.work_dir / "build-sequence-summary.md", "w", encoding="utf-8") as f:
        console = rich.console.Console(file=f, width=sys.maxsize)
        console.print(*output, sep="\n\n")

    with open(ctx.work_dir / "build-sequence-summary.json", "w", encoding="utf-8") as f:
        json.dump(
            [
                dataclasses.asdict(e, dict_factory=BuildSequenceEntry.dict_factory)
                for e in entries
            ],
            f,
        )


def _create_table(
    entries: list[BuildSequenceEntry], **table_kwargs: typing.Any
) -> Table:
    table = Table(**table_kwargs)
    table.add_column("Name", justify="right", no_wrap=True)
    table.add_column("Version", no_wrap=True)
    table.add_column("Wheel", no_wrap=True)
    table.add_column("Source URL")

    platlib_count = 0

    for info in sorted(entries):
        tags = parse_wheel_filename(info.wheel_filename.name)[3]
        if any(t.platform != "any" or t.abi != "none" for t in tags):
            platlib_count += 1
        source_filename = urlparse(info.download_url).path.rsplit("/", 1)[-1]
        table.add_row(
            info.name,
            str(info.version),
            info.wheel_filename.name,
            # escape Rich markup
            rf"\[{source_filename}]({info.download_url})",
        )

    # summary
    table.add_section()
    table.add_row(
        f"total: {len(entries)}",
        None,
        f"platlib: {platlib_count}",
        None,
    )
    return table


def _new_wheel_log_handler(wheel_log: pathlib.Path) -> logging.FileHandler:
    """Create a handler that logs the current thread to the per-wheel file."""
    # Keep only the calling thread's messages so parallel builds do
    # not interleave in each other's log files.
    thread_name = threading.current_thread().name
    handler = logging.FileHandler(filename=str(wheel_log))
    handler.setFormatter(logging.Formatter(VERBOSE_LOG_FMT))
    handler.addFilter(ThreadLogFilter(thread_name))
    return handler


@contextlib.contextmanager
def _wheel_log_handler(wheel_log: pathlib.Path) -> typing.Iterator[None]:
    """Capture this thread's log messages in the per-wheel log file.

    The handler is removed and closed even when the build fails.
    """
    # Attach to the root logger so messages from every logger,
    # including build dependencies, reach the wheel's log file.
    root_logger = logging.getLogger()

    handler = _new_wheel_log_handler(wheel_log)
    root_logger.addHandler(handler)
    try:
        yield
    finally:
        root_logger.removeHandler(handler)
        handler.close()


def _build(
    wkctx: context.WorkContext,
    resolved_version: Version,
    req: Requirement,
    source_download_url: str,
    force: bool,
    cache_wheel_server_url: str | None,
) -> BuildSequenceEntry:
    """Handle one version of one wheel.

    Either:
    1. Reuse an existing wheel we have locally.
    2. Download a pre-built wheel.
    3. Build the wheel from source.
    """
    wheel_filename: pathlib.Path | None = None
    use_exiting_wheel: bool = False

    # Log the details of the build for this one wheel to its own file.
    module_name = overrides.pkgname_to_override_module(req.name)
    wheel_log = wkctx.logs_dir / f"{module_name}-{resolved_version}.log"
    with _wheel_log_handler(wheel_log):
        logger.info("starting processing")
        pbi = wkctx.package_build_info(req)
        prebuilt = pbi.pre_built

        # See if we can reuse an existing wheel.
        if not force:
            wheel_filename = _is_wheel_built(
                wkctx,
                req.name,
                resolved_version,
                cache_wheel_server_url=cache_wheel_server_url,
            )
            if wheel_filename:
                logger.info("using existing wheel from %s", wheel_filename)
                use_exiting_wheel = True

        # Handle prebuilt wheels.
        if prebuilt:
            if not wheel_filename:
                logger.info("downloading prebuilt wheel")
                wheel_filename = wheels.download_prebuilt_wheel(
                    ctx=wkctx,
                    req=req,
                    version=resolved_version,
                    download_url=source_download_url,
                    direct_download_directory=wkctx.wheels_build,
                )
            else:
                # already downloaded prebuilt wheel
                use_exiting_wheel = True

            # Run hooks for both cached and freshly downloaded prebuilt wheels.
            hooks.run_prebuilt_wheel_hooks(
                ctx=wkctx,
                req=req,
                dist_name=req.name,
                dist_version=str(resolved_version),
                wheel_filename=wheel_filename,
            )

        # If we get here and still don't have a wheel filename, then we need to
        # build the wheel.
        if not wheel_filename:
            # Fail before downloading a source that cannot produce an sdist.
            sources.require_build_sdist_hook(ctx=wkctx, req=req)
            downloaded_source = sources.download_source(
                ctx=wkctx,
                req=req,
                version=resolved_version,
                download_url=source_download_url,
            )
            logger.debug(
                "saved source of version %s from %s to %s",
                resolved_version,
                source_download_url,
                downloaded_source.path,
            )

            # Prepare source
            source_root_dir = sources.prepare_source(
                ctx=wkctx,
                req=req,
                source_filename=downloaded_source.path,
                version=resolved_version,
                download_kind=downloaded_source.kind,
            )

            # Build environment
            build_env = build_environment.prepare_build_environment(
                ctx=wkctx,
                req=req,
                version=resolved_version,
                sdist_root_dir=source_root_dir,
            )

            # Make a new source distribution, in case we patched the code.
            sdist_filename = sources.build_sdist(
                ctx=wkctx,
                req=req,
                version=resolved_version,
                sdist_root_dir=source_root_dir,
                build_env=build_env,
            )

            # Build
            wheel_filename = wheels.build_wheel(
                ctx=wkctx,
                req=req,
                sdist_root_dir=source_root_dir,
                version=resolved_version,
                build_env=build_env,
            )

            hooks.run_post_build_hooks(
                ctx=wkctx,
                req=req,
                dist_name=canonicalize_name(req.name),
                dist_version=str(resolved_version),
                sdist_filename=sdist_filename,
                wheel_filename=wheel_filename,
            )

            wkctx.clean_build_dirs(source_root_dir, build_env)

    if (
        prebuilt
        and pbi.source_resolver is not None
        and wheel_filename.parent == wkctx.wheels_prebuilt
    ):
        server.update_wheel_mirror(wkctx, preferred_prebuilt_wheel=wheel_filename)
    else:
        server.update_wheel_mirror(wkctx)

    # The mirror moves wheels from the build directory to downloads;
    # configured prebuilt wheels stay in the prebuilt directory.
    if wheel_filename.parent != wkctx.wheels_prebuilt:
        wheel_filename = wkctx.wheels_downloads / wheel_filename.name

    return BuildSequenceEntry(
        name=canonicalize_name(req.name),
        version=resolved_version,
        prebuilt=prebuilt,
        download_url=source_download_url,
        wheel_filename=wheel_filename,
        skipped=use_exiting_wheel,
    )


def _is_wheel_built(
    wkctx: context.WorkContext,
    dist_name: str,
    resolved_version: Version,
    *,
    cache_wheel_server_url: str | None = None,
) -> pathlib.Path | None:
    req = Requirement(f"{dist_name}=={resolved_version}")
    pbi = wkctx.package_build_info(req)
    # No package index and no local or job cache means there is nothing to reuse.
    if (
        not pbi.wheel_server_url
        and not wkctx.wheel_server_url
        and not cache_wheel_server_url
    ):
        logger.debug(
            "no wheel server configured for %s, skipping existing-wheel check",
            req,
        )
        return None

    try:
        # Package wheel_server_url is exclusive: it replaces local and cache.
        servers = wheels.get_wheel_server_urls(
            wkctx,
            req,
            cache_wheel_server_url=cache_wheel_server_url,
        )
    except Exception:
        logger.debug(
            "could not locate existing wheel %s-%s",
            dist_name,
            resolved_version,
            exc_info=True,
        )
        logger.info("could not locate existing wheel")
        return None

    logger.info(
        "checking if a suitable wheel for %s was already built on %s",
        req,
        servers,
    )
    for server_url in servers:
        try:
            if pbi.wheel_server_url:
                # Upstream pre-built index. Release-age cooldown stays on.
                candidates = wheels.resolve_all_prebuilt_wheels(
                    ctx=wkctx,
                    req=req,
                    wheel_server_urls=[server_url],
                )
            else:
                # Local server and --cache-wheel-server-url are trusted caches.
                candidates = wheels.resolve_all_cached_wheels(
                    ctx=wkctx,
                    req=req,
                    cache_server_url=server_url,
                )
        except Exception:
            logger.debug("wheel not found on %s", server_url, exc_info=True)
            continue

        for url, candidate_version in candidates:
            logger.info("found candidate wheel %s", url)
            try:
                wheel_basename = downloads.extract_filename_from_url(url)
                _, _, build_tag_from_name, wheel_tags = parse_wheel_filename(
                    wheel_basename
                )
            except Exception:
                logger.debug("could not parse candidate wheel %s", url, exc_info=True)
                continue

            # The publisher owns the build number of a pre-built wheel.
            # Changelog tags apply only to wheels Fromager builds.
            if not pbi.pre_built:
                # Keep hook validation errors visible instead of treating them as
                # a cache miss.
                expected_tag = wheels.get_build_tag(
                    ctx=wkctx,
                    req=req,
                    version=candidate_version,
                    wheel_tags=wheel_tags,
                )
                build_tag = expected_tag if expected_tag else (0, "")
                existing_build_tag = (
                    build_tag_from_name if build_tag_from_name else (0, "")
                )
                if (
                    existing_build_tag[0] > build_tag[0]
                    and existing_build_tag[1] == build_tag[1]
                ):
                    raise ValueError(
                        f"{dist_name}: changelog for version {candidate_version} is inconsistent. Found build tag {existing_build_tag} but expected {build_tag}"
                    )
                if existing_build_tag != build_tag:
                    logger.info(
                        "candidate wheel build tag %s does not match expected build tag %s",
                        existing_build_tag,
                        build_tag,
                    )
                    continue

            wheel_filename: pathlib.Path | None = None
            if wheels.is_local_wheel_url(url, wkctx.wheel_server_url):
                logging.debug("found wheel on local server")
                # Use the file the mirror link points to; downloads/ and prebuilt/
                # can hold different wheels with the same name. Without a link,
                # try downloads/.
                wheel_filename = server.find_mirror_wheel(wkctx, wheel_basename) or (
                    wkctx.wheels_downloads / wheel_basename
                )
                if not wheel_filename.exists():
                    logger.info("wheel not found in local cache, preparing to download")
                    wheel_filename = None

            if not wheel_filename:
                try:
                    logger.info("downloading wheel from %s", url)
                    wheel_filename = wheels.download_wheel(
                        req, url, wkctx.wheels_downloads
                    )
                except Exception:
                    logger.debug(
                        "failed to download prebuilt wheel %s-%s",
                        dist_name,
                        candidate_version,
                        exc_info=True,
                    )
                    logger.info("could not download prebuilt wheel")
                    continue

            return wheel_filename

    logger.info("could not locate existing wheel")
    return None


def _build_parallel(
    wkctx: context.WorkContext,
    resolved_version: Version,
    req: Requirement,
    source_download_url: str,
    force: bool,
    cache_wheel_server_url: str | None,
) -> BuildSequenceEntry:
    """
    This function runs in a thread to manage the build of a single package.
    """
    with req_ctxvar_context(req, resolved_version):
        return _build(
            wkctx=wkctx,
            resolved_version=resolved_version,
            req=req,
            source_download_url=source_download_url,
            force=force,
            cache_wheel_server_url=cache_wheel_server_url,
        )


def _nodes_to_string(nodes: typing.Iterable[dependency_graph.DependencyNode]) -> str:
    return ", ".join(sorted(node.key for node in nodes))


@click.command()
@click.option(
    "-f",
    "--force",
    is_flag=True,
    default=False,
    help="rebuild wheels even if they have already been built",
)
@click.option(
    "-c",
    "--cache-wheel-server-url",
    "cache_wheel_server_url",
    help="url to a wheel server from where fromager can check if it had already built the wheel",
)
@click.option(
    "-m",
    "--max-workers",
    type=int,
    default=None,
    help="maximum number of parallel workers to run (default: unlimited)",
)
@click.argument("graph_file")
@click.pass_obj
def build_parallel(
    wkctx: context.WorkContext,
    graph_file: str,
    force: bool,
    cache_wheel_server_url: str | None,
    max_workers: int | None,
) -> None:
    """Build wheels in parallel based on a dependency graph

    GRAPH_FILE is a graph.json file containing the dependency relationships between packages

    Performs parallel builds of wheels based on their dependency relationships.
    Packages that have no dependencies or whose dependencies are already built
    can be built concurrently. By default, all possible packages are built in
    parallel. Use --max-workers to limit the number of concurrent builds.

    A package is queued as soon as its build dependencies are ready, without
    waiting for unrelated builds to finish. Build order and log output are
    therefore no longer deterministic between runs.

    The first failure aborts the run. The command stops queueing new builds,
    cancels builds that are queued but not started yet, waits for builds that
    are already running, and then exits with an error.

    .. versionchanged:: 0.106.0
       Builds are queued continuously as soon as their build dependencies
       are ready instead of waiting for a whole round of builds to finish,
       and a failure cancels queued builds instead of letting them run.
    """
    wkctx.enable_parallel_builds()

    server.start_wheel_server(wkctx)
    wheel_server_urls: list[str] = [wkctx.wheel_server_url]
    if cache_wheel_server_url:
        # put after local server so we always check local server first
        wheel_server_urls.append(cache_wheel_server_url)

    if force:
        logger.info(f"rebuilding all wheels even if they exist in {wheel_server_urls}")
    else:
        logger.info(
            f"skipping builds for versions of packages available at {wheel_server_urls}"
        )

    # Load the dependency graph
    logger.info("reading dependency graph from %s", graph_file)
    graph = dependency_graph.DependencyGraph.from_file(graph_file)
    logger.info("found %i packages to build", len(graph))

    topo = graph.get_build_topology(context=wkctx)
    topo.prepare()
    logger.info(
        "build topology has %i exclusive nodes: %s",
        len(topo.exclusive_nodes),
        _nodes_to_string(topo.exclusive_nodes),
    )
    logger.info(
        "build topology has %i build requirements: %s",
        len(topo.dependency_nodes),
        _nodes_to_string(topo.dependency_nodes),
    )

    pending: dict[BuildSequenceEntryFuture, dependency_graph.DependencyNode] = {}
    built_entries: list[BuildSequenceEntry] = []
    error: RuntimeError | None = None

    with (
        progress.progress_context(total=len(graph)) as progressbar,
        concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor,
    ):

        def update_progressbar_cb(future: concurrent.futures.Future) -> None:
            """Immediately update the progress and mark node as done"""
            if not future.cancelled():
                progressbar.update()

        while topo.is_active() or pending:
            if error is None and topo.is_active():
                # Add newly available nodes to the queue, unless a build
                # for them is already in flight.
                new_nodes = topo.get_available() - set(pending.values())
                for node in new_nodes:
                    with req_ctxvar_context(node.requirement, node.version):
                        if node in topo.exclusive_nodes:
                            logger.info("requires exclusive build")
                        logger.info("ready to build")

                    req = Requirement(f"{node.canonicalized_name}=={node.version}")

                    future = executor.submit(
                        _build_parallel,
                        wkctx=wkctx,
                        resolved_version=node.version,
                        req=req,
                        source_download_url=node.download_url,
                        force=force,
                        cache_wheel_server_url=cache_wheel_server_url,
                    )
                    future.add_done_callback(update_progressbar_cb)
                    pending[future] = node

            if not pending:
                # No builds in flight: either everything is done, or the
                # run is aborting and no further builds are started.
                break

            # Wait for at least one build to complete, then queue whatever
            # became ready in the meantime.
            done, _ = concurrent.futures.wait(
                pending, return_when=concurrent.futures.FIRST_COMPLETED
            )
            for future in done:
                node = pending.pop(future)
                with req_ctxvar_context(node.requirement, node.version):
                    try:
                        entry = future.result()
                    except concurrent.futures.CancelledError:
                        # the build was queued but never started because
                        # another build failed and the run is aborting
                        logger.info("build of %s was cancelled", node.key)
                    except Exception as e:
                        logger.error(f"Failed to build {node.key}: {e}")
                        if error is None:
                            error = RuntimeError(f"Failed to build {node.key}")
                            error.__cause__ = e
                            # Stop queueing new builds and cancel everything
                            # that is queued but not running yet. Builds that
                            # are already running cannot be cancelled, so we
                            # keep draining them below.
                            for queued in pending:
                                queued.cancel()
                    else:
                        # success
                        built_entries.append(entry)
                    finally:
                        # mark node as done, progress bar is updated in callback.
                        topo.done(node)

    if error is not None:
        raise error

    metrics.summarize(wkctx, "Building in parallel")
    _summary(wkctx, built_entries)


build_parallel._fromager_show_build_settings = True  # type: ignore
