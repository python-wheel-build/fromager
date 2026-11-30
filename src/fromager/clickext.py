import contextlib
import logging
import os
import pathlib
import sys
import typing

import click
from click.core import ParameterSource
from packaging.version import Version

from . import context, external_commands, requirements_file

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def output_file_or_stdout(
    path: pathlib.Path | None,
) -> typing.Generator[typing.TextIO, None, None]:
    """Context manager that opens *path* for writing or yields stdout.

    When *path* is ``None``, yields :data:`sys.stdout` (never closed).
    Otherwise opens the file, yields it, and closes on exit.
    """
    if path:
        fh = open(path, "w")
        try:
            yield fh
        finally:
            fh.close()
    else:
        yield sys.stdout


class ClickPath(click.Path):
    """ClickPath that returns pathlib.Path"""

    def convert(
        self,
        value: str | os.PathLike[str],
        param: click.core.Parameter | None,
        ctx: click.core.Context | None,
    ) -> pathlib.Path:
        path = super().convert(value=value, param=param, ctx=ctx)
        if isinstance(path, bytes):
            return pathlib.Path(os.fsdecode(path))
        return pathlib.Path(path)


class PackageVersion(click.ParamType):
    """Package version type that returns a packaging version"""

    name = "package_version"

    def convert(
        self,
        value: str,
        param: click.core.Parameter | None,
        ctx: click.core.Context | None,
    ) -> Version:
        try:
            return Version(value)
        except Exception as e:
            self.fail(
                f"Invalid package version '{value}' ({e})",
                param,
                ctx,
            )


class RequirementType(click.ParamType):
    """RequirementType that returns a requirement type"""

    name = "requirement_type"

    def convert(
        self,
        value: str,
        param: click.core.Parameter | None,
        ctx: click.core.Context | None,
    ) -> requirements_file.RequirementType:
        try:
            return requirements_file.RequirementType(value)
        except Exception:
            self.fail(
                f"Invalid requirement type '{value}', allowed values are {[r.value for r in requirements_file.RequirementType]}",
                param,
                ctx,
            )


class BuildCommand(click.Command):
    """A command that builds packages.

    Build commands log the network isolation setting and verify that
    isolation is available when it is enabled. Both run in ``invoke``,
    after argument parsing, so ``--help`` and non-build commands work on
    hosts without network isolation support.
    """

    def invoke(self, ctx: click.Context) -> typing.Any:
        wkctx = ctx.find_object(context.WorkContext)
        # the main group callback always attaches a WorkContext before
        # any subcommand runs
        assert wkctx is not None
        source = ctx.find_root().get_parameter_source("network_isolation")
        if not wkctx.network_isolation and source == ParameterSource.DEFAULT:
            logger.warning(
                "network isolation: False (not supported on %s); builds "
                "have network access, use --no-network-isolation to "
                "silence this",
                sys.platform,
            )
        else:
            logger.info(f"network isolation: {wkctx.network_isolation}")
        if wkctx.network_isolation:
            try:
                external_commands.detect_network_isolation()
            except ValueError as err:
                ctx.fail(
                    f"network isolation is not available: {err}; "
                    "use --no-network-isolation to build without it"
                )
        return super().invoke(ctx)
