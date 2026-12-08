from __future__ import annotations

import collections
import logging
import os
import pathlib
import re
import shutil
import sys
import tempfile
import typing
import zipfile

import elfdeps
import tomlkit
from packaging.metadata import parse_email
from packaging.requirements import Requirement
from packaging.tags import Tag
from packaging.utils import (
    BuildTag,
    parse_wheel_filename,
)
from packaging.version import Version

from . import (
    dependencies,
    downloads,
    external_commands,
    finders,
    metrics,
    overrides,
    packagesettings,
    requirements_file,
    resolver,
    sbom,
    server,
    sources,
)
from .pkgmetadata.pep376 import verbatim_dist_name

if typing.TYPE_CHECKING:
    from . import build_environment, context

logger = logging.getLogger(__name__)

_BUILD_TAG_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9.]+$")

FROMAGER_BUILD_SETTINGS = "fromager-build-settings"
FROMAGER_ELF_PROVIDES = "fromager-elf-provides.txt"
FROMAGER_ELF_REQUIRES = "fromager-elf-requires.txt"
FROMAGER_BUILD_REQ_PREFIX = "fromager"
# core metadata fields the SBOM license is derived from, keyed by the
# lowercased names parse_email() reports, mapped to their header spelling
_LICENSE_METADATA_FIELDS = {
    "license": "License",
    "license-expression": "License-Expression",
    "classifier": "Classifier",
}


def _validate_build_tag_segments(segments: list[str]) -> None:
    """Validate that each segment matches ``[a-zA-Z0-9.]``."""
    for seg in segments:
        if not isinstance(seg, str):
            raise ValueError(
                f"build_tag_hook must return strings, got {type(seg).__name__}"
            )
        if not _BUILD_TAG_SEGMENT_RE.fullmatch(seg):
            raise ValueError(
                f"build tag hook returned invalid segment {seg!r}: "
                "each segment must match [a-zA-Z0-9.]"
            )


def get_base_build_tag(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    version: Version,
) -> BuildTag:
    """Return the build tag before applying the suffix hook.

    Use the configured build number hook for source wheels. The hook
    receives the public version. Without a hook, use the changelog tag.

    .. versionadded:: 0.107.0
    """
    pbi = ctx.package_build_info(req)
    if pbi.pre_built:
        return ()

    hook = ctx.settings.build_number_hook
    if hook is None:
        return pbi.build_tag(version)

    number = hook(ctx=ctx, req=req, version=Version(version.public))
    if type(number) is not int or number < 0:
        raise ValueError(
            f"{req.name} {version}: build_number_hook must return a nonnegative "
            f"integer, got {number!r}"
        )
    return (number, "")


def get_build_tag(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    version: Version,
    wheel_tags: frozenset[Tag],
) -> BuildTag:
    """Compute the full build tag including any hook-provided suffix.

    Pass the resolved source version to compute the base and suffix. The
    suffix hook should use *wheel_tags* only to distinguish platlib from
    purelib wheels.

    .. versionadded:: 0.99.0

    .. versionchanged:: 0.107.0
       Use the build number hook when configured.
    """
    base_tag = get_base_build_tag(ctx=ctx, req=req, version=version)
    if not base_tag:
        return base_tag

    hook = ctx.settings.build_tag_hook
    if hook is None:
        return base_tag

    raw = hook(ctx=ctx, req=req, version=version, wheel_tags=wheel_tags)
    if isinstance(raw, str | bytes):
        raise ValueError(
            "build_tag_hook must return a sequence of strings, not a single string"
        )
    segments = list(raw)
    _validate_build_tag_segments(segments)

    if not segments:
        return base_tag

    suffix = base_tag[1] + "_" + "_".join(segments)
    return (base_tag[0], suffix)


def _log_existing_sboms(
    req: Requirement,
    dist_info_dir: pathlib.Path,
) -> None:
    """Log any existing SBOM files found in the wheel's .dist-info/sboms/ directory."""
    sboms_dir = dist_info_dir / "sboms"
    if not sboms_dir.is_dir():
        return
    sbom_files = sorted(sboms_dir.iterdir())
    if sbom_files:
        names = [f.name for f in sbom_files]
        logger.info(
            "%s: found existing SBOM files in wheel: %s",
            req.name,
            ", ".join(names),
        )


def _extra_metadata_elfdeps(
    ctx: context.WorkContext,
    req: Requirement,
    wheel_root_dir: pathlib.Path,
    dist_info_dir: pathlib.Path,
) -> typing.Iterable[elfdeps.ELFInfo]:
    """Analyze a wheel's ELF dependencies and add info files

    Logs and returns library dependencies and library provides. Writes
    requirements to dist-info.
    """
    # mapping of required libraries to list of versions
    requires: set[elfdeps.SOInfo] = set()
    provides: set[elfdeps.SOInfo] = set()
    runpaths: set[str] = set()
    elfinfos: list[elfdeps.ELFInfo] = []

    settings = elfdeps.ELFAnalyzeSettings(filter_soname=True)
    for info in elfdeps.analyze_dirtree(wheel_root_dir, settings=settings):
        if info.filename is not None:
            relname = str(info.filename.relative_to(wheel_root_dir))
        else:
            relname = "n/a"
        logger.debug(
            f"{relname} ({info.soname}) "
            f"requires {sorted(info.requires)}, "
            f"provides {sorted(info.provides)}"
        )
        provides.update(info.provides)
        requires.update(info.requires)
        if info.runpath is not None:
            runpaths.update(info.runpath)
        elfinfos.append(info)

    # Don't list provided names as requirements
    requires = requires.difference(provides)

    if requires:
        reqmap: dict[str, list[str]] = collections.defaultdict(list)
        for r in requires:
            reqmap[r.soname].append(r.version)

        names = sorted(
            name for name in reqmap if not name.startswith(("ld-linux", "rtld"))
        )
        logger.info("Requires libraries: %s", ", ".join(names))
        for name, versions in sorted(reqmap.items()):
            logger.debug(
                "Requires %s(%s)",
                name,
                ", ".join(v for v in versions if v),
            )

        requires_file = dist_info_dir / FROMAGER_ELF_REQUIRES
        with requires_file.open("w", encoding="utf-8") as f:
            for soinfo in sorted(requires):
                f.write(f"{soinfo}\n")

    if provides:
        names = sorted(p.soname for p in provides)
        logger.info("Provides libraries: %s", ", ".join(names))

        provides_file = dist_info_dir / FROMAGER_ELF_PROVIDES
        with provides_file.open("w", encoding="utf-8") as f:
            for soinfo in sorted(provides):
                f.write(f"{soinfo}\n")

    if runpaths:
        logger.info("Libraries have runpath: %s", " ".join(sorted(runpaths)))

    return elfinfos


def extract_info_from_wheel_file(
    req: Requirement, wheel_file: pathlib.Path
) -> tuple[str, Version, BuildTag, frozenset[Tag]]:
    """Extract metadata from a wheel filename.

    Returns the **verbatim** dist name (not normalized) because the
    dist-info directory inside the wheel uses the original casing
    (e.g. ``MarkupSafe``, not ``markupsafe``).
    """
    _, version, build_tag, wheel_tags = parse_wheel_filename(wheel_file.name)
    dist_name = verbatim_dist_name(wheel_file.name)
    return (dist_name, version, build_tag, wheel_tags)


def default_add_extra_metadata_to_wheels(
    ctx: context.WorkContext,
    req: Requirement,
    version: Version,
    extra_environ: dict[str, str],
    sdist_root_dir: pathlib.Path,
    dist_info_dir: pathlib.Path,
) -> dict[str, typing.Any]:
    """Default implementation returns empty dict - no extra metadata."""
    return {}


@metrics.timeit(description="add extra metadata to wheels")
def add_extra_metadata_to_wheels(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    version: Version,
    extra_environ: dict[str, str],
    sdist_root_dir: pathlib.Path,
    wheel_file: pathlib.Path,
) -> pathlib.Path:
    """Unpack a wheel, inject extra metadata, and repack with a build tag.

    Unpacks the wheel, validates dist-info, adds plugin metadata, build
    settings, requirement files, ELF dependency info (Linux only), and
    an SBOM. Repacks with ``wheel pack`` and deletes the original.
    """
    pbi = ctx.package_build_info(req)
    dist_name, dist_version, _, wheel_tags = extract_info_from_wheel_file(
        req, wheel_file
    )
    dist_filename = f"{dist_name}-{dist_version}"

    with tempfile.TemporaryDirectory() as dir_name:
        wheel_root_dir = pathlib.Path(dir_name) / dist_filename
        wheel_root_dir.mkdir()
        with zipfile.ZipFile(str(wheel_file)) as zf:
            for infolist in zf.filelist:
                # Check for path traversal attempts
                if (
                    os.path.isabs(infolist.filename)
                    or ".." in pathlib.Path(infolist.filename).parts
                ):
                    raise ValueError(f"Unsafe path in wheel: {infolist.filename}")
                zf.extract(infolist, wheel_root_dir)
                # the higher 16 bits store the permissions and type of file (i.e. stat.filemode)
                # the lower bits of this give us the permission
                permissions = infolist.external_attr >> 16 & 0o777
                wheel_root_dir.joinpath(infolist.filename).chmod(permissions)

        dist_info_dir = wheel_root_dir / f"{dist_filename}.dist-info"
        if not dist_info_dir.is_dir():
            raise ValueError(f"{wheel_file} does not contain {dist_info_dir.name}")

        _log_existing_sboms(req, dist_info_dir)

        data_to_add = overrides.find_and_invoke(
            req.name,
            "add_extra_metadata_to_wheels",
            default_add_extra_metadata_to_wheels,
            ctx=ctx,
            req=req,
            version=version,
            extra_environ=extra_environ,
            sdist_root_dir=sdist_root_dir,
            dist_info_dir=dist_info_dir,
        )
        if not isinstance(data_to_add, dict):
            logger.warning(
                "unexpected return type from plugin add_extra_metadata_to_wheels. Expected dictionary. Will ignore"
            )
            data_to_add = {}

        if pbi.has_config:
            settings = pbi.serialize(mode="json", exclude_defaults=False)
        else:
            settings = {}
        if data_to_add:
            settings["metadata-from-plugin"] = data_to_add
        build_file = dist_info_dir / FROMAGER_BUILD_SETTINGS
        build_file.write_text(tomlkit.dumps(settings))

        req_files = sdist_root_dir.parent.glob("*-requirements.txt")
        for req_file in req_files:
            shutil.copy(
                req_file, dist_info_dir / f"{FROMAGER_BUILD_REQ_PREFIX}-{req_file.name}"
            )

        if any(tag.platform != "all" for tag in wheel_tags):
            # platlib wheel
            if sys.platform == "linux":
                _extra_metadata_elfdeps(
                    ctx=ctx,
                    req=req,
                    wheel_root_dir=wheel_root_dir,
                    dist_info_dir=dist_info_dir,
                )
            else:
                logger.debug(
                    "shared library dependency analysis not implemented for %s",
                    sys.platform,
                )
        else:
            logger.debug("%s is a purelib wheel", req.name)

        sbom_settings = ctx.settings.sbom_settings
        if sbom_settings is not None:
            metadata_file = dist_info_dir / "METADATA"
            if not metadata_file.is_file():
                raise FileNotFoundError(
                    f"{wheel_file.name} has no {dist_info_dir.name}/METADATA"
                )
            # Raw parsing: validated `Metadata` access raises on invalid
            # upstream values, which must not fail the build.
            raw_metadata, unparsed = parse_email(metadata_file.read_bytes())
            unparsed_license_fields = [
                _LICENSE_METADATA_FIELDS[name]
                for name in unparsed
                if name in _LICENSE_METADATA_FIELDS
            ]
            if unparsed_license_fields:
                logger.warning(
                    "%s: cannot parse license metadata field(s) %s; "
                    "SBOM license information will be incomplete",
                    req.name,
                    ", ".join(unparsed_license_fields),
                )
            sbom_doc = sbom.generate_sbom(
                ctx=ctx,
                req=req,
                version=version,
                metadata=raw_metadata,
                unparsed_fields=unparsed_license_fields,
                # dist_version comes from the wheel filename and includes
                # any local version added by a patch, so the SBOM
                # identifies the wheel that actually contains it
                wheel_version=dist_version,
            )
            sbom.merge_cyclonedx_sboms(
                sbom=sbom_doc,
                sboms_dir=dist_info_dir / "sboms",
                name=req.name,
                version=str(dist_version),
            )
            sbom.write_sbom(sbom=sbom_doc, dist_info_dir=dist_info_dir)

        build_tag = get_build_tag(
            ctx=ctx, req=req, version=version, wheel_tags=wheel_tags
        )
        if not build_tag:
            build_tag = (0, "")

        cmd = [
            "wheel",
            "pack",
            str(wheel_root_dir),
            "--dest-dir",
            str(wheel_file.parent),
            "--build-number",
            f"{build_tag[0]}{build_tag[1]}",
        ]

        external_commands.run(
            cmd,
            cwd=dir_name,
            network_isolation=ctx.network_isolation,
        )

    wheel_file.unlink(missing_ok=True)
    wheels = list(wheel_file.parent.glob(f"{dist_filename}-*.whl"))
    if wheels:
        logger.info(
            f"added extra metadata and build tag {build_tag}, wheel renamed from {wheel_file.name} to {wheels[0].name}"
        )
        return wheels[0]
    raise FileNotFoundError("Could not locate new wheels file")


def validate_wheel_filename(
    req: Requirement,
    version: Version,
    wheel_file: pathlib.Path,
) -> None:
    """Check that wheel matches requirement name and version"""
    wheel_name, wheel_version, _, _ = parse_wheel_filename(wheel_file.name)
    dependencies.validate_dist_name_version(
        req=req,
        version=version,
        what=wheel_file.name,
        dist_name=wheel_name,
        dist_version=wheel_version,
    )


@metrics.timeit(description="build wheels")
def build_wheel(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    sdist_root_dir: pathlib.Path,
    version: Version,
    build_env: build_environment.BuildEnvironment,
) -> pathlib.Path:
    pbi = ctx.package_build_info(req)
    logger.info(
        f"building {ctx.variant} wheel for {req} in {sdist_root_dir} "
        f"writing to {ctx.wheels_build}"
    )

    # add package and variant env vars, package's parallel job vars, and
    # build_env's virtual env vars.
    extra_environ = packagesettings.get_extra_environ(
        ctx=ctx,
        req=req,
        sdist_root_dir=sdist_root_dir,
        version=version,
        build_env=build_env,
    )

    if pbi.build_ext_parallel:
        logger.warning(
            "%s: build_ext_parallel is deprecated and will be removed in a "
            "future release. The parallel build feature for extensions is unsafe and "
            "can cause build failures or miscompiled wheels. This option is now ignored.",
            req.name,
        )

    overrides.find_and_invoke(
        req.name,
        "build_wheel",
        default_build_wheel,
        ctx=ctx,
        build_env=build_env,
        extra_environ=extra_environ,
        req=req,
        version=version,
        sdist_root_dir=sdist_root_dir,
        build_dir=pbi.build_dir(sdist_root_dir),
    )

    wheels = list(ctx.wheels_build.glob("*.whl"))
    if len(wheels) != 1:
        raise FileNotFoundError(
            f"Expected 1 built wheel in {ctx.wheels_build}, got {len(wheels)}"
        )
    tmp_wheel_file = wheels[0]

    # validate location and file name
    if tmp_wheel_file.parent != ctx.wheels_build:
        raise ValueError(
            f"{tmp_wheel_file!r} is not in wheels build directory {ctx.wheels_build!r}"
        )
    validate_wheel_filename(req=req, version=version, wheel_file=tmp_wheel_file)

    # add extra metadata and validate again
    new_wheel_file: pathlib.Path = add_extra_metadata_to_wheels(
        ctx=ctx,
        req=req,
        version=version,
        extra_environ=extra_environ,
        sdist_root_dir=sdist_root_dir,
        wheel_file=tmp_wheel_file,
    )
    validate_wheel_filename(req=req, version=version, wheel_file=new_wheel_file)

    # invalidate uv cache, so the new wheel is picked up. The step is only
    # relevant for local development when a package is rebuilt multiple times
    # without bumping the build tag.
    ctx.uv_clean_cache(req)

    return new_wheel_file


def pep517_build_wheel(
    ctx: context.WorkContext,
    build_env: build_environment.BuildEnvironment,
    extra_environ: dict[str, str],
    req: Requirement,
    sdist_root_dir: pathlib.Path,
    version: Version,
    build_dir: pathlib.Path,
) -> pathlib.Path:
    """Use the PEP 517 API to build a wheel distribution"""
    logger.debug(f"building wheel in {build_dir} with {extra_environ}")

    hook_caller = dependencies.get_build_backend_hook_caller(
        ctx=ctx,
        req=req,
        build_dir=build_dir,
        override_environ=extra_environ,
        build_env=build_env,
        log_filename=str(sdist_root_dir.parent / "build.log"),
    )

    pbi = ctx.package_build_info(req)
    wheel_filename = hook_caller.build_wheel(
        str(ctx.wheels_build),
        config_settings=pbi.config_settings,
    )
    logger.debug("built wheel %s", wheel_filename)

    return ctx.wheels_build / wheel_filename


def default_build_wheel(
    ctx: context.WorkContext,
    build_env: build_environment.BuildEnvironment,
    extra_environ: dict[str, str],
    req: Requirement,
    sdist_root_dir: pathlib.Path,
    version: Version,
    build_dir: pathlib.Path,
) -> pathlib.Path:
    return pep517_build_wheel(
        ctx=ctx,
        build_env=build_env,
        extra_environ=extra_environ,
        req=req,
        sdist_root_dir=sdist_root_dir,
        version=version,
        build_dir=build_dir,
    )


def download_wheel(
    req: Requirement,
    wheel_url: str,
    output_directory: pathlib.Path,
) -> pathlib.Path:
    wheel_filename = output_directory / downloads.extract_filename_from_url(wheel_url)
    if not wheel_filename.exists():
        logger.info(f"downloading pre-built wheel {wheel_url}")
        wheel_filename = downloads.download_wheel(
            destination_dir=output_directory,
            url=wheel_url,
        )
        logger.info(f"saved wheel to {wheel_filename}")
    else:
        logger.info(f"have existing wheel {wheel_filename}")

    return wheel_filename


def is_local_wheel_url(wheel_url: str, wheel_server_url: str | None) -> bool:
    """Return whether a wheel URL belongs to the local wheel mirror.

    .. versionadded:: 0.103.0
    """
    if not wheel_server_url:
        return False
    return wheel_url.startswith(wheel_server_url.rstrip("/") + "/")


def download_prebuilt_wheel(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    version: Version,
    download_url: str,
    direct_download_directory: pathlib.Path,
) -> pathlib.Path:
    """Download a prebuilt wheel via its resolver or the direct wheel path.

    Configured external wheels use the resolver download contract. For a
    local-mirror URL, configured wheels reuse the exact file the mirror
    serves. Legacy wheels use the direct wheel downloader.

    .. versionadded:: 0.103.0
    """
    source_resolver = ctx.package_build_info(req).source_resolver
    if source_resolver is not None and not source_resolver.resolves_prebuilt_wheel:
        raise ValueError(
            f"{req}: source resolver {source_resolver.provider!r} "
            "does not resolve prebuilt wheels"
        )
    if source_resolver is None:
        return download_wheel(req, download_url, direct_download_directory)
    if is_local_wheel_url(download_url, ctx.wheel_server_url):
        # Reuse the exact file the local mirror serves. Fall back to the direct
        # downloader when the local mirror has no link for this file.
        mirror_wheel = server.find_mirror_wheel(
            ctx, downloads.extract_filename_from_url(download_url)
        )
        if mirror_wheel is not None:
            return mirror_wheel
        return download_wheel(req, download_url, direct_download_directory)

    downloaded: packagesettings.DownloadedSource = sources.download_source(
        ctx=ctx, req=req, version=version, download_url=download_url
    )
    wheel_path = downloaded.path
    if wheel_path.parent != ctx.wheels_prebuilt:
        ctx.wheels_prebuilt.mkdir(parents=True, exist_ok=True)
        staged_path = ctx.wheels_prebuilt / wheel_path.name
        with tempfile.NamedTemporaryFile(
            dir=ctx.wheels_prebuilt,
            prefix=f".tmp.{wheel_path.name}.",
            delete=False,
        ) as temporary_file:
            temporary_path = pathlib.Path(temporary_file.name)
        try:
            shutil.copy2(wheel_path, temporary_path)
            os.replace(temporary_path, staged_path)
        finally:
            temporary_path.unlink(missing_ok=True)
        return staged_path
    return wheel_path


def get_wheel_server_urls(
    ctx: context.WorkContext, req: Requirement, *, cache_wheel_server_url: str | None
) -> list[str]:
    pbi = ctx.package_build_info(req)
    wheel_server_urls: list[str] = []
    if pbi.wheel_server_url:
        # use only the wheel server from settings if it is defined. Do not fallback to other URLs
        wheel_server_urls.append(pbi.wheel_server_url)
    else:
        if ctx.wheel_server_url:
            # local wheel server
            wheel_server_urls.append(ctx.wheel_server_url)
        if cache_wheel_server_url:
            # put cache after local server so we always check local server first
            wheel_server_urls.append(cache_wheel_server_url)
        if not wheel_server_urls:
            raise ValueError("no wheel server urls configured")
    return wheel_server_urls


def get_prebuilt_wheel_provider(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    wheel_server_url: str,
    req_type: requirements_file.RequirementType | None = None,
) -> resolver.BaseProvider:
    """Create a provider for resolving prebuilt wheels from a wheel server.

    Returns a provider configured to search for wheels (not sdists) that match
    the current platform.
    """
    return typing.cast(
        resolver.BaseProvider,
        overrides.find_and_invoke(
            req.name,
            "get_resolver_provider",
            resolver.default_resolver_provider,
            ctx=ctx,
            req=req,
            include_sdists=False,
            include_wheels=True,
            sdist_server_url=wheel_server_url,
            req_type=req_type,
            # pre-built wheels must match platform
            ignore_platform=False,
        ),
    )


def _resolve_all_cached_wheels(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    cache_server_url: str,
) -> list[tuple[str, Version]]:
    """Return matching wheels from a trusted cache server."""
    provider = finders.PyPICacheProvider(
        cache_server_url=cache_server_url,
        constraints=ctx.constraints,
    )
    results = resolver.find_all_matching_from_provider(provider, req)
    return [(str(wheel_url), version) for wheel_url, version in results]


@metrics.timeit(description="resolve wheel")
def resolve_all_cached_wheels(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    cache_server_url: str,
) -> list[tuple[str, Version]]:
    """Return all matching wheels from a trusted cache server.

    Uses ``PyPICacheProvider`` -- no cooldown, no hooks, no upload-time checks.
    """
    return _resolve_all_cached_wheels(
        ctx=ctx, req=req, cache_server_url=cache_server_url
    )


@metrics.timeit(description="resolve wheel")
def resolve_cached_wheel(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    cache_server_url: str,
) -> tuple[str, Version]:
    """Resolve the best wheel from a trusted cache server (local or remote)."""
    results = _resolve_all_cached_wheels(
        ctx=ctx, req=req, cache_server_url=cache_server_url
    )
    return results[0]


def _resolve_all_prebuilt_wheels(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    wheel_server_urls: list[str],
    req_type: requirements_file.RequirementType | None = None,
) -> list[tuple[str, Version]]:
    """Return all matching wheel versions from the first successful server.

    Tries wheel servers in order and returns all matching versions from the
    first server that has any matches. Results are sorted by version (highest first).

    Raises ExceptionGroup if no server has matching wheels.
    """
    excs: list[Exception] = []
    for url in wheel_server_urls:
        try:
            # Get provider for this wheel server
            provider = get_prebuilt_wheel_provider(
                ctx=ctx, req=req, wheel_server_url=url, req_type=req_type
            )
            provider.cooldown = resolver.resolve_package_cooldown(
                ctx, req, req_type=req_type
            )

            # Get all matching candidates from provider
            results = resolver.find_all_matching_from_provider(provider, req)
            # find_all_matching_from_provider never returns empty list - raises instead
            return results
        except Exception as e:
            excs.append(e)

    raise ExceptionGroup(
        f"Could not find a prebuilt wheel for {req} on {' or '.join(wheel_server_urls)}",
        excs,
    )


@metrics.timeit(description="resolve wheel")
def resolve_all_prebuilt_wheels(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    wheel_server_urls: list[str],
    req_type: requirements_file.RequirementType | None = None,
) -> list[tuple[str, Version]]:
    """Return all matching prebuilt wheels from the first successful server."""
    return _resolve_all_prebuilt_wheels(
        ctx=ctx, req=req, wheel_server_urls=wheel_server_urls, req_type=req_type
    )


@metrics.timeit(description="resolve wheel")
def resolve_prebuilt_wheel(
    *,
    ctx: context.WorkContext,
    req: Requirement,
    wheel_server_urls: list[str],
    req_type: requirements_file.RequirementType | None = None,
) -> tuple[str, Version]:
    """Return (URL, version) for the best matching pre-built wheel.

    Tries wheel servers in order and returns the highest matching version
    from the first server that succeeds.
    """
    results = _resolve_all_prebuilt_wheels(
        ctx=ctx, req=req, wheel_server_urls=wheel_server_urls, req_type=req_type
    )
    # Return highest version (first in sorted list)
    wheel_url, version = results[0]
    return str(wheel_url), version
