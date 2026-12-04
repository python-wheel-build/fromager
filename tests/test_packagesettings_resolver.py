from __future__ import annotations

import dataclasses
import io
import pathlib
import re
import shutil
import subprocess
import tarfile
import textwrap
import typing
import zipfile
from unittest import mock

import pydantic
import pytest
import resolvelib
import yaml
from packaging.requirements import Requirement
from packaging.version import Version
from wheel.wheelfile import WheelFile

from fromager import finders, packagesettings, resolver, sources
from fromager.context import WorkContext
from fromager.log import req_ctxvar_context
from fromager.packagesettings import VersionMapGitResolver
from fromager.packagesettings._resolver import (
    AbstractResolver,
    BuildSDist,
    DownloadedSource,
    DownloadKind,
    GitHubTagCloneResolver,
    GitHubTagDownloadResolver,
    GitLabTagCloneResolver,
    GitLabTagDownloadResolver,
    HookPrebuiltResolver,
    HookSDistResolver,
    NotAvailableResolver,
    PyPIDownloadResolver,
    PyPIGitResolver,
    PyPIPrebuiltResolver,
    PyPISDistResolver,
    SourceResolver,
)
from fromager.packagesettings._typedefs import MODEL_CONFIG
from fromager.requirements_file import RequirementType


def _custom_matcher_factory(ctx: WorkContext) -> re.Pattern[str]:
    """Test matcher factory with the ``func(ctx)`` signature."""
    return re.compile(r"^(release-.+)$")


def _bad_matcher_returns_string(ctx: WorkContext) -> str:
    """Returns a string instead of a pattern or callable."""
    return "not a matcher"


def _bad_matcher_returns_no_groups(ctx: WorkContext) -> re.Pattern[str]:
    """Returns a pattern with no capture groups."""
    return re.compile(r"^v?\d.*$")


def _bad_matcher_returns_bad_sig(ctx: WorkContext) -> typing.Callable[..., None]:
    """Returns a callable with wrong signature."""

    def bad_func(x: str) -> None:
        return None

    return bad_func


_REQ = Requirement("test-pkg")
_REQ_TYPE = RequirementType.INSTALL
_VERSION = Version("1.2.3")
_URL_SDIST = "https://pypi.test/packages/test-pkg-1.2.3.tar.gz"
_URL_WHEEL = "https://pypi.test/packages/test_pkg-1.2.3-py3-none-any.whl"
_URL_TARBALL = "https://download.test/test-pkg-1.2.3.tar.gz"
_URL_GIT = "git+https://code.test/project/repo.git@refs/tags/v1.2.3"
_URL_GITHUB_TARBALL = "https://api.github.com/repos/org/repo/tarball/v1.2.3"
_URL_GITHUB_CLONE = "git+https://github.com/python-wheel-build/fromager@v1.2.3"
_URL_GITLAB_TARBALL = (
    "https://gitlab.test/group/project/-/archive/v1.2.3/project-v1.2.3.tar.gz"
)
_URL_GITLAB_CLONE = "git+https://gitlab.test/python-wheel-build/fromager@v1.2.3"


class _SourceWrapper(pydantic.BaseModel):
    """Mirrors the ``source:`` key in a package settings YAML file."""

    model_config = MODEL_CONFIG
    source: SourceResolver


def _parse(raw_yaml: str) -> SourceResolver:
    """Parse a YAML string with a ``source:`` key into a resolver model."""
    data = yaml.safe_load(textwrap.dedent(raw_yaml))
    wrapper = _SourceWrapper.model_validate(data)
    return wrapper.source


def test_resolver_requires_build_sdist_strategy() -> None:
    """Require every resolver to declare an sdist build strategy."""
    with pytest.raises(pydantic.ValidationError, match="build_sdist"):
        AbstractResolver.model_validate({"provider": "test"})


@pytest.mark.parametrize(
    "provider",
    ["pypi-prebuilt", "hook-prebuilt", "not-available"],
)
def test_resolver_rejects_unsupported_build_sdist_strategy(provider: str) -> None:
    """Keep fixed resolver strategies from accepting a different build method."""
    with pytest.raises(pydantic.ValidationError, match="build_sdist"):
        _parse(f"source:\n  provider: {provider}\n  build_sdist: pep517\n")


# -- PyPI resolvers -----------------------------------------------------------


class TestPyPISDistResolver:
    YAML = """\
        source:
          provider: pypi-sdist
          index_url: https://pypi.test/simple
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, PyPISDistResolver)
        assert r.provider == "pypi-sdist"
        assert str(r.index_url) == "https://pypi.test/simple"
        assert r.build_sdist is BuildSDist.tarball_build_dir
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset({DownloadKind.sdist})

    def test_default_index_url(self) -> None:
        r = PyPISDistResolver(provider="pypi-sdist")
        assert str(r.index_url) == "https://pypi.org/simple/"

    def test_parse_explicit_pep517(self) -> None:
        """Allow opting into PEP 517 for a downloaded sdist."""
        r = _parse(
            """\
                source:
                  provider: pypi-sdist
                  index_url: https://pypi.test/simple
                  build_sdist: pep517
            """
        )
        assert r.build_sdist is BuildSDist.pep517

    def test_cooldown_override(self) -> None:
        r = PyPISDistResolver(provider="pypi-sdist", min_release_age=7)
        assert r.min_release_age == 7

    def test_cooldown_disabled(self) -> None:
        r = PyPISDistResolver(provider="pypi-sdist", min_release_age=0)
        assert r.min_release_age == 0

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.PyPIProvider)
        assert p.include_sdists is True
        assert p.include_wheels is False
        assert p.sdist_server_url == "https://pypi.test/simple"
        assert p.ignore_platform is False
        assert p.override_download_url is None
        assert p.cooldown is None

    def test_cooldown_negative(self) -> None:
        with pytest.raises(pydantic.ValidationError, match="min_release_age"):
            PyPISDistResolver(provider="pypi-sdist", min_release_age=-1)

    @mock.patch("fromager.downloads.download_sdist")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected = tmp_context.sdists_downloads / "test-pkg-1.2.3.tar.gz"
        mock_dl.return_value = expected
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected
        assert result.kind is DownloadKind.sdist
        mock_dl.assert_called_once_with(
            destination_dir=tmp_context.sdists_downloads,
            url=_URL_SDIST,
            destination_filename="test-pkg-1.2.3.tar.gz",
        )


class TestPyPIPrebuiltResolver:
    YAML = """\
        source:
          provider: pypi-prebuilt
          index_url: https://pypi.test/simple
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, PyPIPrebuiltResolver)
        assert r.provider == "pypi-prebuilt"
        assert str(r.index_url) == "https://pypi.test/simple"
        assert r.build_sdist is None
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is True
        assert r.download_kinds == frozenset({DownloadKind.prebuilt_wheel})

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.PyPIProvider)
        assert p.include_sdists is False
        assert p.include_wheels is True
        assert p.sdist_server_url == "https://pypi.test/simple"
        assert p.ignore_platform is False

    @mock.patch("fromager.downloads.download_wheel")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected = tmp_context.wheels_prebuilt / "test_pkg-1.2.3-py3-none-any.whl"
        mock_dl.return_value = expected
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_WHEEL)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected
        assert result.kind is DownloadKind.prebuilt_wheel
        mock_dl.assert_called_once_with(
            destination_dir=tmp_context.wheels_prebuilt,
            url=_URL_WHEEL,
        )


class TestPyPIDownloadResolver:
    YAML = """\
        source:
          provider: pypi-download
          index_url: https://pypi.test/simple
          download_url: https://download.test/pkg-{version}.tar.gz
          download_kind: tarball
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, PyPIDownloadResolver)
        assert r.provider == "pypi-download"
        assert str(r.index_url) == "https://pypi.test/simple"
        assert "%7Bversion%7D" in str(r.download_url)
        assert r.build_sdist is BuildSDist.tarball_build_dir
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kind == DownloadKind.tarball
        assert r.download_kinds == frozenset({DownloadKind.sdist, DownloadKind.tarball})

    def test_parse_explicit_pep517(self) -> None:
        """Allow opting into PEP 517 for a custom source archive."""
        r = _parse(
            """\
                source:
                  provider: pypi-download
                  index_url: https://pypi.test/simple
                  download_url: https://download.test/pkg-{version}.tar.gz
                  download_kind: tarball
                  build_sdist: pep517
            """
        )
        assert r.build_sdist is BuildSDist.pep517

    def test_download_kind_sdist(self) -> None:
        r = _parse("""\
            source:
              provider: pypi-download
              download_url: https://download.test/pkg-{version}.tar.gz
              download_kind: sdist
        """)
        assert isinstance(r, PyPIDownloadResolver)
        assert r.download_kind == DownloadKind.sdist

    def test_download_kind_rejects_invalid(self) -> None:
        with pytest.raises(pydantic.ValidationError, match="download_kind"):
            _parse("""\
                source:
                  provider: pypi-download
                  download_url: https://download.test/pkg-{version}.tar.gz
                  download_kind: prebuilt_wheel
            """)

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.PyPIProvider)
        assert p.include_sdists is True
        assert p.include_wheels is True
        assert p.sdist_server_url == "https://pypi.test/simple"
        assert p.ignore_platform is True
        assert p.override_download_url == ("https://download.test/pkg-{version}.tar.gz")

    def test_missing_version_template(self) -> None:
        with pytest.raises(pydantic.ValidationError, match="version"):
            PyPIDownloadResolver(
                provider="pypi-download",
                download_url="https://download.test/pkg-latest.tar.gz",  # type: ignore[arg-type]
                download_kind=DownloadKind.tarball,
            )

    @mock.patch("fromager.downloads.download_url")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected = tmp_context.sdists_downloads / "test-pkg-1.2.3.tar.gz"
        mock_dl.return_value = expected
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_TARBALL)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected
        assert result.kind is DownloadKind.tarball
        mock_dl.assert_called_once_with(
            destination_dir=tmp_context.sdists_downloads,
            url=_URL_TARBALL,
            destination_filename="test-pkg-1.2.3.tar.gz",
        )

    @mock.patch("fromager.downloads.download_url")
    def test_download_canonicalizes_tarball_name(
        self, mock_dl: mock.MagicMock, tmp_context: WorkContext
    ) -> None:
        """Name the tarball with the canonical package name."""
        r = _parse(self.YAML)

        r.download(tmp_context, Requirement("Foo_Bar"), _VERSION, _URL_TARBALL)

        mock_dl.assert_called_once_with(
            destination_dir=tmp_context.sdists_downloads,
            url=_URL_TARBALL,
            destination_filename="foo-bar-1.2.3.tar.gz",
        )


def _git(repo: pathlib.Path, *args: str) -> str:
    """Run git in *repo* with a test identity and return its output."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@pkg.test",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _make_tagged_repo(repo: pathlib.Path) -> pathlib.Path:
    """Create a Git repository with one commit tagged ``v1.2.3``."""
    repo.mkdir()
    _git(repo, "init")
    (repo / "pyproject.toml").write_text("[build-system]\nrequires = []\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial source")
    _git(repo, "tag", "v1.2.3")
    return repo


class TestPyPIGitResolver:
    YAML = """\
        source:
          provider: pypi-git
          index_url: https://pypi.test/simple
          clone_url: https://github.com/python-wheel-build/fromager.git
          tag: 'v{version}'
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, PyPIGitResolver)
        assert r.provider == "pypi-git"
        assert str(r.index_url) == "https://pypi.test/simple"
        assert str(r.clone_url) == (
            "https://github.com/python-wheel-build/fromager.git"
        )
        assert r.tag == "v{version}"
        assert r.build_sdist == BuildSDist.pep517
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset({DownloadKind.git_checkout})

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.PyPIProvider)
        assert p.include_sdists is True
        assert p.include_wheels is True
        assert p.sdist_server_url == "https://pypi.test/simple"
        assert p.ignore_platform is True
        assert p.override_download_url == (
            "git+https://github.com/python-wheel-build/fromager.git"
            "@refs/tags/v{version}"
        )

    def test_missing_version_in_tag(self) -> None:
        with pytest.raises(pydantic.ValidationError, match="version"):
            PyPIGitResolver(
                provider="pypi-git",
                clone_url="https://github.com/org/repo.git",  # type: ignore[arg-type]
                tag="latest",
            )

    @pytest.mark.parametrize(
        "clone_url", ["https://git.test/", "ssh://git@git.test/repo.git"]
    )
    def test_clone_url(self, clone_url: str) -> None:
        """Preserve support for server-root URLs and SSH usernames."""
        r = PyPIGitResolver(
            provider="pypi-git",
            clone_url=pydantic.AnyUrl(clone_url),
            tag="v{version}",
        )

        assert str(r.clone_url) == clone_url

    @pytest.mark.parametrize(
        "clone_url",
        [
            "http://git.test/repo.git",
            "ssh://git.test",
            "ssh:///project/repo.git",
            "https://git.test/repo.git?x=1",
            "https://git.test/repo.git#fragment",
            "https://git.test/repo.git?",
            "https://git.test/repo.git#",
        ],
    )
    def test_invalid_clone_url(self, clone_url: str) -> None:
        """Reject clone URLs that cannot form valid checkout URLs."""
        with pytest.raises(pydantic.ValidationError, match="clone_url"):
            PyPIGitResolver(
                provider="pypi-git",
                clone_url=pydantic.AnyUrl(clone_url),
                tag="v{version}",
            )

    @mock.patch("fromager.downloads.download_git_source")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected_dest = (
            tmp_context.work_dir / f"{_REQ.name}-{_VERSION}" / f"{_REQ.name}-{_VERSION}"
        )
        mock_dl.return_value = expected_dest
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_GIT)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected_dest
        assert result.kind is DownloadKind.git_checkout
        mock_dl.assert_called_once_with(
            destination_dir=expected_dest,
            vcs_url=_URL_GIT,
        )

    def test_download_rejects_existing_checkout_without_cleanup(
        self, tmp_context: WorkContext
    ) -> None:
        tmp_context.cleanup = False
        checkout = (
            tmp_context.work_dir / f"{_REQ.name}-{_VERSION}" / f"{_REQ.name}-{_VERSION}"
        )
        checkout.mkdir(parents=True)
        (checkout / ".git").mkdir()
        (checkout / "keep.txt").write_text("prepared")

        with pytest.raises(FileExistsError, match="enable cleanup"):
            _parse(self.YAML).download(tmp_context, _REQ, _VERSION, _URL_GIT)

        assert (checkout / "keep.txt").read_text() == "prepared"

    def test_download_cleans_checkout_before_reclone(
        self, tmp_context: WorkContext
    ) -> None:
        checkout = (
            tmp_context.work_dir / f"{_REQ.name}-{_VERSION}" / f"{_REQ.name}-{_VERSION}"
        )
        checkout.mkdir(parents=True)
        (checkout / "old.txt").write_text("old")
        (checkout.parent / "build-meta.json").write_text("old")

        def clone(*, destination_dir: pathlib.Path, vcs_url: str) -> pathlib.Path:
            assert vcs_url == _URL_GIT
            destination_dir.mkdir(parents=True)
            (destination_dir / "new.txt").write_text("new")
            return destination_dir

        with mock.patch("fromager.downloads.download_git_source", side_effect=clone):
            result = _parse(self.YAML).download(tmp_context, _REQ, _VERSION, _URL_GIT)

        assert result == DownloadedSource(checkout, DownloadKind.git_checkout)
        assert (checkout / "new.txt").read_text() == "new"
        assert not (checkout / "old.txt").exists()
        assert not (checkout.parent / "build-meta.json").exists()

    def test_download_preserves_non_checkout_on_collision(
        self, tmp_context: WorkContext
    ) -> None:
        tmp_context.cleanup = False
        checkout = (
            tmp_context.work_dir / f"{_REQ.name}-{_VERSION}" / f"{_REQ.name}-{_VERSION}"
        )
        checkout.mkdir(parents=True)
        (checkout / "keep.txt").write_text("existing source")
        meta_file = checkout.parent / "build-meta.json"
        meta_file.write_text("existing metadata")

        with pytest.raises(FileExistsError, match="already exists"):
            _parse(self.YAML).download(tmp_context, _REQ, _VERSION, _URL_GIT)

        assert (checkout / "keep.txt").read_text() == "existing source"
        assert meta_file.read_text() == "existing metadata"

    def test_local_git_checkout_prepares_and_reclones(
        self, tmp_context: WorkContext, tmp_path: pathlib.Path
    ) -> None:
        repo = _make_tagged_repo(tmp_path / "repo")
        url = f"git+file://{repo}@refs/tags/v1.2.3"
        source_resolver = _parse(self.YAML)
        tmp_context.cleanup = False
        package_dir = tmp_context.work_dir / f"{_REQ.name}-{_VERSION}"
        (package_dir / "other-dir").mkdir(parents=True)
        (package_dir / "build-meta.json").write_text("stale")

        downloaded = source_resolver.download(tmp_context, _REQ, _VERSION, url)
        assert (package_dir / "other-dir").is_dir()
        assert (package_dir / "build-meta.json").read_text() == "stale"
        prepared = sources.prepare_source(
            ctx=tmp_context,
            req=_REQ,
            source_filename=downloaded.path,
            version=_VERSION,
            download_kind=downloaded.kind,
        )
        (prepared / "keep.txt").write_text("prepared")
        with pytest.raises(FileExistsError, match="already exists"):
            source_resolver.download(tmp_context, _REQ, _VERSION, url)

        assert downloaded.kind is DownloadKind.git_checkout
        assert prepared == downloaded.path
        assert (prepared / ".git").is_dir()
        assert (prepared / "keep.txt").read_text() == "prepared"
        assert sources.read_build_meta(prepared.parent)["source-filename"] == str(
            prepared
        )

        tmp_context.cleanup = True
        recloned = source_resolver.download(tmp_context, _REQ, _VERSION, url)

        assert recloned.path == prepared
        assert (recloned.path / ".git").is_dir()
        assert not (recloned.path / "keep.txt").exists()
        assert not (package_dir / "other-dir").exists()
        assert not (recloned.path.parent / "build-meta.json").exists()

    @pytest.mark.parametrize("cleanup", [True, False])
    @pytest.mark.parametrize("first_name", ["test-pkg", "test_pkg"])
    def test_download_reuses_clean_checkout_offline(
        self,
        tmp_context: WorkContext,
        tmp_path: pathlib.Path,
        cleanup: bool,
        first_name: str,
    ) -> None:
        repo = _make_tagged_repo(tmp_path / "repo")
        url = f"git+file://{repo}@refs/tags/v1.2.3"
        source_resolver = _parse(self.YAML)
        first = source_resolver.download(
            tmp_context, Requirement(first_name), _VERSION, url
        )
        # Git status does not report files inside ".git".
        marker = first.path / ".git" / "fromager-test-marker"
        marker.write_text("first clone")
        # Without the source repository, any clone attempt fails.
        shutil.rmtree(repo)
        tmp_context.cleanup = cleanup

        second = source_resolver.download(tmp_context, _REQ, _VERSION, url)

        assert second == first
        assert second.path == (
            tmp_context.work_dir / "test-pkg-1.2.3" / "test-pkg-1.2.3"
        )
        assert marker.read_text() == "first clone"
        assert (second.path / "pyproject.toml").is_file()

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ("other_ref", "HEAD is not at 'refs/tags/v2.0'"),
            ("other_repo", "cloned from a different repository"),
        ],
    )
    def test_download_does_not_reuse_mismatched_checkout(
        self,
        tmp_context: WorkContext,
        tmp_path: pathlib.Path,
        change: str,
        reason: str,
    ) -> None:
        repo = _make_tagged_repo(tmp_path / "repo")
        _git(repo, "commit", "--allow-empty", "-m", "Second commit")
        _git(repo, "tag", "v2.0")
        source_resolver = _parse(self.YAML)
        first = source_resolver.download(
            tmp_context, _REQ, _VERSION, f"git+file://{repo}@refs/tags/v1.2.3"
        )
        marker = first.path / ".git" / "fromager-test-marker"
        marker.write_text("first clone")
        if change == "other_ref":
            url = f"git+file://{repo}@refs/tags/v2.0"
        else:
            other_repo = tmp_path / "other-repo"
            _git(tmp_path, "clone", str(repo), str(other_repo))
            url = f"git+file://{other_repo}@refs/tags/v1.2.3"

        tmp_context.cleanup = False
        with pytest.raises(FileExistsError, match=re.escape(reason)):
            source_resolver.download(tmp_context, _REQ, _VERSION, url)
        assert marker.is_file()

        tmp_context.cleanup = True
        recloned = source_resolver.download(tmp_context, _REQ, _VERSION, url)

        assert recloned.path == first.path
        assert not marker.exists()
        expected_head = _git(repo, "rev-parse", url.rpartition("@")[2]).strip()
        assert _git(recloned.path, "rev-parse", "HEAD").strip() == expected_head


class TestVersionMapGitResolver:
    """Cover configuration, version selection, and mapped Git checkouts."""

    YAML = """\
        source:
          provider: versionmap-git
          clone_url: https://git.test/project/repo.git
          build_sdist: pep517
          versionmap:
            '1.0': abad1deaabad1deaabad1deaabad1deaabad1dea
            '1.1': refs/tags/1.1
    """

    def test_parse(self) -> None:
        """Load mapped refs separate from the clone URL."""
        r = _parse(self.YAML)

        assert isinstance(r, VersionMapGitResolver)
        assert str(r.clone_url) == "https://git.test/project/repo.git"
        assert r.versionmap == {
            "1.0": "abad1deaabad1deaabad1deaabad1deaabad1dea",
            "1.1": "refs/tags/1.1",
        }
        assert r.build_sdist is BuildSDist.pep517
        assert r.download_kinds == frozenset({DownloadKind.git_checkout})
        assert r.resolves_prebuilt_wheel is False
        assert r.supports_override_hooks is False

    def test_default_build_sdist_strategy(self) -> None:
        """Default Git source builds to PEP 517."""
        r = _parse(self.YAML.replace("          build_sdist: pep517\n", ""))

        assert r.build_sdist is BuildSDist.pep517

    @pytest.mark.parametrize(
        ("requirement", "constraint", "version", "ref"),
        [
            ("test-pkg", None, "1.1", "refs/tags/1.1"),
            ("test-pkg==1.0", None, "1.0", "abad1deaabad1deaabad1deaabad1deaabad1dea"),
            (
                "test-pkg",
                "test-pkg<1.1",
                "1.0",
                "abad1deaabad1deaabad1deaabad1deaabad1dea",
            ),
        ],
    )
    def test_resolver_provider(
        self,
        tmp_context: WorkContext,
        requirement: str,
        constraint: str | None,
        version: str,
        ref: str,
    ) -> None:
        """Select mapped refs using both requirements and constraints."""
        r = _parse(self.YAML)
        if constraint:
            tmp_context.constraints.add_constraint(constraint)
        req = Requirement(requirement)

        p = r.resolver_provider(tmp_context, req, _REQ_TYPE)
        results = resolver.find_all_matching_from_provider(p, req)

        assert isinstance(p, resolver.VersionMapProvider)
        assert p.package_name == req.name
        assert p.clone_url == "https://git.test/project/repo.git"
        assert p.version_map["1.0"] == "abad1deaabad1deaabad1deaabad1deaabad1dea"
        assert p.req_type is _REQ_TYPE
        assert results[0] == (f"git+{p.clone_url}@{ref}", Version(version))

    def test_resolver_no_match(self, tmp_context: WorkContext) -> None:
        """Fail when no configured version matches the requirement."""
        req = Requirement("test-pkg>=2")
        p = _parse(self.YAML).resolver_provider(tmp_context, req, None)

        with pytest.raises(resolvelib.resolvers.ResolverException):
            resolver.find_all_matching_from_provider(p, req)

    @pytest.mark.parametrize(
        "clone_url",
        [
            "https://git.test/project/repo.git",
            "ssh://git@git.test/project/repo.git",
            "https://git.test/",
        ],
    )
    def test_clone_url(self, clone_url: str) -> None:
        """Accept HTTPS and SSH repository URLs."""
        r = _parse(self.YAML.replace("https://git.test/project/repo.git", clone_url))

        assert isinstance(r, VersionMapGitResolver)
        assert str(r.clone_url) == clone_url

    @pytest.mark.parametrize(
        "clone_url",
        [
            "http://git.test/repo.git",
            "ssh://git.test",
            "ssh:///project/repo.git",
            "https://git.test/repo.git?x=1",
            "https://git.test/repo.git#fragment",
            "https://git.test/repo.git?",
            "https://git.test/repo.git#",
        ],
    )
    def test_invalid_clone_url(self, clone_url: str) -> None:
        """Reject clone URLs that cannot form valid checkout URLs."""
        with pytest.raises(pydantic.ValidationError, match="clone_url"):
            _parse(self.YAML.replace("https://git.test/project/repo.git", clone_url))

    @pytest.mark.parametrize(
        "clone_url",
        [
            "https://test-token@git.test/repo.git",
            "https://user:test-token@git.test/repo.git",
            "https://:test-token@git.test/repo.git",
            "ssh://git:test-token@git.test/repo.git",
        ],
    )
    def test_rejects_clone_credentials(self, clone_url: str) -> None:
        """Prevent embedded credentials from reaching resolved URLs and graphs."""
        with pytest.raises(RuntimeError, match="credentials") as exc_info:
            packagesettings.PackageSettings.from_string(
                _REQ.name,
                self.YAML.replace("https://git.test/project/repo.git", clone_url),
            )

        assert "test-token" not in str(exc_info.value)

    @pytest.mark.parametrize("ref", ["a" * 40, "a" * 64])
    def test_full_commit_ids(self, ref: str) -> None:
        """Accept full SHA-1 and SHA-256 object IDs."""
        r = VersionMapGitResolver(
            provider="versionmap-git",
            clone_url=pydantic.AnyUrl("https://git.test/project/repo.git"),
            versionmap={"1.0": ref},
        )

        assert r.versionmap == {"1.0": ref}

    @pytest.mark.parametrize(
        "versionmap",
        [
            {},
            {"latest": "refs/tags/1.0"},
            {"1.0": ""},
            {"1.0": "abad1dea"},
            {"1.0": "-f"},
            {"1.0": "HEAD"},
            {"1.0": "refs/tags/v1.0~1"},
            {"1.0": "refs/tags/v1.0^"},
            {"1.0": "refs/tags/a..b"},
            {"1.0": "refs/tags/.hidden"},
            {"1.0": "refs/tags/v1.lock"},
            {"1.0": "refs//v1"},
            {"1.0": "refs/tags/v1."},
            {"1.0": "refs/tags/v1[0]"},
            {"1.0": "refs/tags/v1\\0"},
            {"1.0": "https://pkg.test/source.tar.gz"},
            {"1.0": "ref with spaces"},
            {"1.0": "refs/tags/release\n1.0"},
            {"1.0": "refs/tags/release@1.0"},
            {"1.0": "refs/tags/release#1.0"},
            {"1.0": "refs/tags/release?1.0"},
        ],
    )
    def test_invalid_versionmap(self, versionmap: dict[str, str]) -> None:
        """Reject invalid versions and refs that cannot form checkout URLs."""
        with pytest.raises(pydantic.ValidationError, match="versionmap"):
            VersionMapGitResolver(
                provider="versionmap-git",
                clone_url=pydantic.AnyUrl("https://git.test/project/repo.git"),
                versionmap=versionmap,
            )

    @pytest.mark.parametrize("duplicate", ["1.0.0", "v1.0"])
    def test_duplicate_versions(self, duplicate: str) -> None:
        """Reject equivalent version keys before one ref overwrites another."""
        with pytest.raises(pydantic.ValidationError, match="duplicate version"):
            VersionMapGitResolver(
                provider="versionmap-git",
                clone_url=pydantic.AnyUrl("https://git.test/project/repo.git"),
                versionmap={"1.0": "refs/tags/first", duplicate: "refs/tags/second"},
            )

    @mock.patch("fromager.downloads.download_git_source")
    def test_download_uses_recorded_url(
        self, mock_dl: mock.MagicMock, tmp_context: WorkContext
    ) -> None:
        """Replay the resolved URL even when the configuration's ref differs."""
        expected = tmp_context.work_dir / "test-pkg-1.0" / "test-pkg-1.0"
        mock_dl.return_value = expected
        url = "git+https://git.test/project/repo.git@refs/tags/recorded"

        result = _parse(self.YAML).download(tmp_context, _REQ, Version("1.0"), url)

        assert result == DownloadedSource(expected, DownloadKind.git_checkout)
        mock_dl.assert_called_once_with(destination_dir=expected, vcs_url=url)

    @pytest.mark.parametrize(
        "ref",
        [
            "commit",
            "custom-commit",
            "refs/tags/v1.2.3",
            "refs/heads/release",
            "refs/pull/123/head",
        ],
    )
    def test_configured_source_checks_out_mapped_ref(
        self,
        tmp_context: WorkContext,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        ref: str,
    ) -> None:
        """Resolve YAML settings, check out an older ref, and prepare its source."""
        repo = _make_tagged_repo(tmp_path / "repo")
        commit = _git(repo, "rev-parse", "HEAD").strip()
        (repo / "new.txt").write_text("newer commit")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "New source")
        latest_commit = _git(repo, "rev-parse", "HEAD").strip()
        if ref == "custom-commit":
            commit = _git(
                repo, "commit-tree", f"{commit}^{{tree}}", "-m", "Custom source"
            ).strip()
            _git(repo, "update-ref", "refs/pull/123/head", commit)
            ref = "commit"
        if ref == "commit":
            ref = commit
        else:
            _git(repo, "update-ref", ref, commit)
        # Resolve the configured HTTPS URL against a local repository offline.
        monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://git.test/project/repo.git")
        monkeypatch.setenv("GIT_CONFIG_KEY_1", "clone.defaultRemoteName")
        monkeypatch.setenv("GIT_CONFIG_VALUE_1", "upstream")
        ps = packagesettings.PackageSettings.from_string(
            _REQ.name,
            f"""\
source:
  provider: versionmap-git
  clone_url: https://git.test/project/repo.git
  versionmap:
    '1.2.3': {ref}
    '2.0': {latest_commit}
""",
        )
        tmp_context.settings = packagesettings.Settings(
            settings=packagesettings.SettingsFile(),
            package_settings=[ps],
            variant=tmp_context.variant,
            patches_dir=tmp_path / "patches",
            max_jobs=1,
        )
        tmp_context.constraints.add_constraint("test-pkg<2")

        with req_ctxvar_context(_REQ):
            url, version = sources.resolve_source(
                ctx=tmp_context, req=_REQ, sdist_server_url=resolver.PYPI_SERVER_URL
            )
            downloaded = sources.download_source(
                ctx=tmp_context, req=_REQ, version=version, download_url=url
            )
            # Reuse the checkout even when the source repository is unavailable.
            repo.rename(tmp_path / "offline-repo")
            assert (
                sources.download_source(
                    ctx=tmp_context, req=_REQ, version=version, download_url=url
                )
                == downloaded
            )
            prepared = sources.prepare_source(
                ctx=tmp_context,
                req=_REQ,
                version=version,
                source_filename=downloaded.path,
                download_kind=downloaded.kind,
            )

        assert version == _VERSION
        assert url == f"git+https://git.test/project/repo.git@{ref}"
        assert downloaded.kind is DownloadKind.git_checkout
        assert prepared == downloaded.path
        assert _git(prepared, "rev-parse", "HEAD").strip() == commit
        assert not (prepared / "new.txt").exists()


# -- Git source resolvers ----------------------------------------------------


class TestGitHubTagDownloadResolver:
    YAML = """\
        source:
          provider: github-tag-download
          project_url: https://github.com/python-wheel-build/fromager
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, GitHubTagDownloadResolver)
        assert r.provider == "github-tag-download"
        assert str(r.project_url) == ("https://github.com/python-wheel-build/fromager")
        assert callable(r.matcher_factory)
        assert r.build_sdist == BuildSDist.pep517
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset({DownloadKind.tarball})

    def test_explicit_matcher_factory(self) -> None:
        r = _parse("""\
            source:
              provider: github-tag-download
              project_url: https://github.com/python-wheel-build/fromager
              matcher_factory: tests.test_packagesettings_resolver:_custom_matcher_factory
        """)
        assert isinstance(r, GitHubTagDownloadResolver)
        assert callable(r.matcher_factory)
        assert r.matcher_factory.__name__ == "_custom_matcher_factory"

    def test_cooldown_override(self) -> None:
        r = GitHubTagDownloadResolver(
            provider="github-tag-download",
            project_url="https://github.com/python-wheel-build/fromager",  # type: ignore[arg-type]
            min_release_age=14,
        )
        assert r.min_release_age == 14

    def test_project_url_rejects_http(self) -> None:
        with pytest.raises(pydantic.ValidationError, match="https"):
            GitHubTagDownloadResolver(
                provider="github-tag-download",
                project_url="http://github.com/org/repo",  # type: ignore[arg-type]
            )

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.GitHubTagProvider)
        assert p.organization == "python-wheel-build"
        assert p.repo == "fromager"
        assert p.override_download_url is None
        assert p.cooldown is None

    def test_matcher_factory_rejects_non_callable_return(
        self, tmp_context: WorkContext
    ) -> None:
        r = GitHubTagDownloadResolver(
            provider="github-tag-download",
            project_url="https://github.com/python-wheel-build/fromager",  # type: ignore[arg-type]
            matcher_factory=_bad_matcher_returns_string,  # type: ignore[arg-type]
        )
        with pytest.raises(TypeError, match=r"expected re\.Pattern or callable"):
            r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    def test_matcher_factory_rejects_no_groups(self, tmp_context: WorkContext) -> None:
        r = GitHubTagDownloadResolver(
            provider="github-tag-download",
            project_url="https://github.com/python-wheel-build/fromager",  # type: ignore[arg-type]
            matcher_factory=_bad_matcher_returns_no_groups,  # type: ignore[arg-type]
        )
        with pytest.raises(ValueError, match="exactly one match group"):
            r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    def test_matcher_factory_rejects_bad_signature(
        self, tmp_context: WorkContext
    ) -> None:
        r = GitHubTagDownloadResolver(
            provider="github-tag-download",
            project_url="https://github.com/python-wheel-build/fromager",  # type: ignore[arg-type]
            matcher_factory=_bad_matcher_returns_bad_sig,  # type: ignore[arg-type]
        )
        with pytest.raises(TypeError, match=r"identifier.*item"):
            r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    def test_project_url_rejects_dot_git(self) -> None:
        with pytest.raises(pydantic.ValidationError, match=r"\.git"):
            GitHubTagDownloadResolver(
                provider="github-tag-download",
                project_url="https://github.com/org/repo.git",  # type: ignore[arg-type]
            )

    @mock.patch("fromager.downloads.download_url")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected = tmp_context.sdists_downloads / "test-pkg-1.2.3.tar.gz"
        mock_dl.return_value = expected
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_GITHUB_TARBALL)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected
        assert result.kind is DownloadKind.tarball
        mock_dl.assert_called_once_with(
            destination_dir=tmp_context.sdists_downloads,
            url=_URL_GITHUB_TARBALL,
            destination_filename="test-pkg-1.2.3.tar.gz",
        )


class TestGitHubTagCloneResolver:
    YAML = """\
        source:
          provider: github-tag-git
          project_url: https://github.com/python-wheel-build/fromager
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, GitHubTagCloneResolver)
        assert r.provider == "github-tag-git"
        assert str(r.project_url) == "https://github.com/python-wheel-build/fromager"
        assert callable(r.matcher_factory)
        assert r.build_sdist == BuildSDist.pep517
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset({DownloadKind.git_checkout})

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.GitHubTagProvider)
        assert p.organization == "python-wheel-build"
        assert p.repo == "fromager"
        assert p.override_download_url == (
            "git+https://github.com/python-wheel-build/fromager@{tagname}"
        )

    @mock.patch("fromager.downloads.download_git_source")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected_dest = (
            tmp_context.work_dir / f"{_REQ.name}-{_VERSION}" / f"{_REQ.name}-{_VERSION}"
        )
        mock_dl.return_value = expected_dest
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_GITHUB_CLONE)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected_dest
        assert result.kind is DownloadKind.git_checkout
        mock_dl.assert_called_once_with(
            destination_dir=expected_dest,
            vcs_url=_URL_GITHUB_CLONE,
        )


class TestGitLabTagDownloadResolver:
    YAML = """\
        source:
          provider: gitlab-tag-download
          project_url: https://gitlab.test/python-wheel-build/fromager
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, GitLabTagDownloadResolver)
        assert r.provider == "gitlab-tag-download"
        assert str(r.project_url) == "https://gitlab.test/python-wheel-build/fromager"
        assert callable(r.matcher_factory)
        assert r.build_sdist == BuildSDist.pep517
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset({DownloadKind.tarball})

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.GitLabTagProvider)
        assert p.project_path == "python-wheel-build/fromager"
        assert "gitlab.test" in p.server_url
        assert p.override_download_url is None

    @mock.patch("fromager.downloads.download_url")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected = tmp_context.sdists_downloads / "test-pkg-1.2.3.tar.gz"
        mock_dl.return_value = expected
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_GITLAB_TARBALL)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected
        assert result.kind is DownloadKind.tarball
        mock_dl.assert_called_once_with(
            destination_dir=tmp_context.sdists_downloads,
            url=_URL_GITLAB_TARBALL,
            destination_filename="test-pkg-1.2.3.tar.gz",
        )


class TestGitLabTagCloneResolver:
    YAML = """\
        source:
          provider: gitlab-tag-git
          project_url: https://gitlab.test/python-wheel-build/fromager
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, GitLabTagCloneResolver)
        assert r.provider == "gitlab-tag-git"
        assert str(r.project_url) == "https://gitlab.test/python-wheel-build/fromager"
        assert callable(r.matcher_factory)
        assert r.build_sdist == BuildSDist.pep517
        assert r.min_release_age is None
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset({DownloadKind.git_checkout})

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        assert isinstance(p, resolver.GitLabTagProvider)
        assert p.project_path == "python-wheel-build/fromager"
        assert "gitlab.test" in p.server_url
        assert p.override_download_url == (
            "git+https://gitlab.test/python-wheel-build/fromager@{tagname}"
        )

    @mock.patch("fromager.downloads.download_git_source")
    def test_download(self, mock_dl: mock.MagicMock, tmp_context: WorkContext) -> None:
        expected_dest = (
            tmp_context.work_dir / f"{_REQ.name}-{_VERSION}" / f"{_REQ.name}-{_VERSION}"
        )
        mock_dl.return_value = expected_dest
        r = _parse(self.YAML)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_GITLAB_CLONE)
        assert isinstance(result, DownloadedSource)
        assert result.path == expected_dest
        assert result.kind is DownloadKind.git_checkout
        mock_dl.assert_called_once_with(
            destination_dir=expected_dest,
            vcs_url=_URL_GITLAB_CLONE,
        )


# -- Special resolvers --------------------------------------------------------


class TestNotAvailableResolver:
    YAML = """\
        source:
          provider: not-available
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, NotAvailableResolver)
        assert r.provider == "not-available"
        assert r.supports_override_hooks is False
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset()

    def test_resolver_provider(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        with pytest.raises(ValueError, match="not available"):
            r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    def test_download(self, tmp_context: WorkContext) -> None:
        r = _parse(self.YAML)
        with pytest.raises(ValueError, match="not available"):
            r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)


class TestHookSDistResolver:
    YAML = """\
        source:
          provider: hook-sdist
          index_url: https://index.test/simple
          build_sdist: tarball-build-dir
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, HookSDistResolver)
        assert r.provider == "hook-sdist"
        assert str(r.index_url) == "https://index.test/simple"
        assert r.build_sdist is BuildSDist.tarball_build_dir
        assert r.supports_override_hooks is True
        assert r.resolves_prebuilt_wheel is False
        assert r.download_kinds == frozenset(
            {DownloadKind.sdist, DownloadKind.tarball, DownloadKind.git_checkout}
        )

    @pytest.mark.parametrize(
        "build_method",
        [
            BuildSDist.pep517,
            BuildSDist.tarball_build_dir,
            BuildSDist.tarball_root_dir,
            BuildSDist.hook,
        ],
    )
    def test_build_sdist_method(self, build_method: BuildSDist) -> None:
        """Load the hook sdist build method from YAML."""
        r = _parse(
            f"source:\n  provider: hook-sdist\n  build_sdist: {build_method.value}\n"
        )

        assert r.build_sdist is build_method

    def test_build_sdist_deprecated_tarball_alias(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Normalize the deprecated tarball alias and log a warning."""
        r = _parse("source:\n  provider: hook-sdist\n  build_sdist: tarball\n")

        assert r.build_sdist is BuildSDist.tarball_build_dir
        assert "<n/a>: source.build_sdist 'tarball' is deprecated" in caplog.text

    def test_build_sdist_method_required(self) -> None:
        """Require a build method because hook artifacts need different strategies."""
        with pytest.raises(pydantic.ValidationError, match="build_sdist"):
            _parse("source:\n  provider: hook-sdist\n")

    def test_default_index_url(self) -> None:
        """Source hook profiles may use the standard PyPI index."""
        r = _parse(
            "source:\n  provider: hook-sdist\n  build_sdist: tarball-build-dir\n"
        )

        assert isinstance(r, HookSDistResolver)
        assert str(r.index_url) == "https://pypi.org/simple/"

    @mock.patch("fromager.packagesettings._resolver.overrides.find_override_method")
    def test_resolver_provider(
        self,
        find_override_method: mock.Mock,
        tmp_context: WorkContext,
    ) -> None:
        r = _parse(self.YAML)
        provider = resolver.GenericProvider(version_source=lambda identifier: [])
        captured: dict[str, object] = {}

        def hook(
            ctx: WorkContext,
            req: Requirement,
            include_sdists: bool,
            include_wheels: bool,
            sdist_server_url: str,
            req_type: RequirementType | None = None,
            ignore_platform: bool = False,
        ) -> resolver.BaseProvider:
            captured.update(
                ctx=ctx,
                req=req,
                include_sdists=include_sdists,
                include_wheels=include_wheels,
                sdist_server_url=sdist_server_url,
                req_type=req_type,
                ignore_platform=ignore_platform,
            )
            return provider

        find_override_method.return_value = hook

        result = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

        assert result is provider
        assert captured == {
            "ctx": tmp_context,
            "req": _REQ,
            "include_sdists": True,
            "include_wheels": False,
            "sdist_server_url": "https://index.test/simple",
            "req_type": _REQ_TYPE,
            "ignore_platform": False,
        }


class TestHookPrebuiltResolver:
    YAML = """\
        source:
          provider: hook-prebuilt
          index_url: https://index.test/simple
    """

    def test_parse(self) -> None:
        r = _parse(self.YAML)
        assert isinstance(r, HookPrebuiltResolver)
        assert r.provider == "hook-prebuilt"
        assert str(r.index_url) == "https://index.test/simple"
        assert r.supports_override_hooks is True
        assert r.resolves_prebuilt_wheel is True
        assert r.download_kinds == frozenset({DownloadKind.prebuilt_wheel})

    def test_index_url_required(self) -> None:
        """Require an explicit index to avoid silently using public PyPI."""
        with pytest.raises(pydantic.ValidationError, match="index_url"):
            _parse("source:\n  provider: hook-prebuilt\n")

    @mock.patch("fromager.packagesettings._resolver.overrides.find_override_method")
    def test_resolver_provider(
        self,
        find_override_method: mock.Mock,
        tmp_context: WorkContext,
    ) -> None:
        r = _parse(self.YAML)
        provider = resolver.GenericProvider(version_source=lambda identifier: [])
        captured: dict[str, object] = {}

        def hook(
            ctx: WorkContext,
            req: Requirement,
            include_sdists: bool,
            include_wheels: bool,
            sdist_server_url: str,
            req_type: RequirementType | None = None,
            ignore_platform: bool = False,
        ) -> resolver.BaseProvider:
            captured.update(
                ctx=ctx,
                req=req,
                include_sdists=include_sdists,
                include_wheels=include_wheels,
                sdist_server_url=sdist_server_url,
                req_type=req_type,
                ignore_platform=ignore_platform,
            )
            return provider

        find_override_method.return_value = hook

        result = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

        assert result is provider
        assert captured == {
            "ctx": tmp_context,
            "req": _REQ,
            "include_sdists": False,
            "include_wheels": True,
            "sdist_server_url": "https://index.test/simple",
            "req_type": _REQ_TYPE,
            "ignore_platform": False,
        }
        find_override_method.assert_called_once_with(
            _REQ.name,
            "get_resolver_provider",
        )


def _parse_hook_profile(provider: str) -> SourceResolver:
    """Parse the test YAML for the ``hook-sdist`` or ``hook-prebuilt`` profile."""
    if provider == "hook-sdist":
        return _parse(TestHookSDistResolver.YAML)
    return _parse(TestHookPrebuiltResolver.YAML)


@pytest.mark.parametrize(
    ("provider", "kind"),
    [
        ("hook-sdist", DownloadKind.sdist),
        ("hook-sdist", DownloadKind.tarball),
        ("hook-sdist", DownloadKind.git_checkout),
        ("hook-prebuilt", DownloadKind.prebuilt_wheel),
    ],
)
def test_hook_download_preserves_typed_result_and_arguments(
    tmp_context: WorkContext, provider: str, kind: DownloadKind
) -> None:
    """Preserve the hook's explicit kind and forward the legacy arguments."""
    r = _parse_hook_profile(provider)
    url = _URL_WHEEL if r.resolves_prebuilt_wheel else _URL_SDIST
    expected = DownloadedSource(path=tmp_context.work_dir / "artifact", kind=kind)
    captured: dict[str, object] = {}

    def hook(
        ctx: WorkContext,
        req: Requirement,
        version: Version,
        download_url: str,
        sdists_downloads_dir: pathlib.Path,
    ) -> DownloadedSource:
        captured.update(
            ctx=ctx,
            req=req,
            version=version,
            download_url=download_url,
            sdists_downloads_dir=sdists_downloads_dir,
        )
        return expected

    with (
        mock.patch(
            "fromager.overrides.find_override_method", return_value=hook
        ) as find_hook,
        mock.patch.object(type(r), "_download") as fallback,
    ):
        result = r.download(tmp_context, _REQ, _VERSION, url)

    assert result is expected
    assert captured == {
        "ctx": tmp_context,
        "req": _REQ,
        "version": _VERSION,
        "download_url": url,
        "sdists_downloads_dir": tmp_context.sdists_downloads,
    }
    find_hook.assert_called_once_with(_REQ.name, "download_source")
    fallback.assert_not_called()


def test_hook_download_passes_non_url_ref_unchanged(
    tmp_context: WorkContext,
) -> None:
    """Pass a bare commit SHA to the download hook as ``download_url``.

    Version-map plugins store a commit SHA instead of a URL.
    """
    r = _parse(TestHookSDistResolver.YAML)
    sha = "0123456789abcdef0123456789abcdef01234567"
    expected = DownloadedSource(
        path=tmp_context.work_dir / "checkout", kind=DownloadKind.git_checkout
    )
    captured: dict[str, object] = {}

    def hook(version: Version, download_url: str) -> DownloadedSource:
        captured.update(version=version, download_url=download_url)
        return expected

    with mock.patch("fromager.overrides.find_override_method", return_value=hook):
        result = r.download(tmp_context, _REQ, _VERSION, sha)

    assert result is expected
    assert captured == {"version": _VERSION, "download_url": sha}


@pytest.mark.parametrize(
    ("provider", "filename", "kind"),
    [
        ("hook-sdist", "test-pkg-1.2.3.tar.gz", DownloadKind.sdist),
        ("hook-sdist", "test-pkg-1.2.3.zip", DownloadKind.sdist),
        (
            "hook-prebuilt",
            "test_pkg-1.2.3-py3-none-any.whl",
            DownloadKind.prebuilt_wheel,
        ),
    ],
)
def test_hook_download_adapts_legacy_path_and_narrow_signature(
    tmp_context: WorkContext, provider: str, filename: str, kind: DownloadKind
) -> None:
    """Adapt bare paths without requiring hooks to accept every argument."""
    r = _parse_hook_profile(provider)
    expected = tmp_context.work_dir / filename

    def hook(req: Requirement, version: Version) -> pathlib.Path:
        assert req == _REQ
        assert version == _VERSION
        return expected

    with mock.patch("fromager.overrides.find_override_method", return_value=hook):
        result = r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)

    assert result == DownloadedSource(path=expected, kind=kind)


@pytest.mark.parametrize("provider", ["hook-sdist", "hook-prebuilt"])
@pytest.mark.parametrize(
    ("hook_result", "error_type", "message"),
    [
        (None, TypeError, "expected pathlib.Path or DownloadedSource"),
        ("not-a-path", TypeError, "expected pathlib.Path or DownloadedSource"),
        (42, TypeError, "expected pathlib.Path or DownloadedSource"),
        (
            (pathlib.Path("source"), DownloadKind.sdist),
            TypeError,
            "expected pathlib.Path or DownloadedSource",
        ),
        (
            DownloadedSource(
                path=typing.cast(pathlib.Path, "source"), kind=DownloadKind.sdist
            ),
            TypeError,
            "DownloadedSource.path must be pathlib.Path",
        ),
        (
            DownloadedSource(
                path=pathlib.Path("source"), kind=typing.cast(DownloadKind, "sdist")
            ),
            TypeError,
            "DownloadedSource.kind must be DownloadKind",
        ),
        (
            DownloadedSource(path=pathlib.Path("source"), kind=DownloadKind.any_source),
            ValueError,
            "unsupported kind 'any_source'",
        ),
        (
            DownloadedSource(
                path=pathlib.Path("source"), kind=DownloadKind.not_available
            ),
            ValueError,
            "unsupported kind 'n/a'",
        ),
    ],
)
def test_hook_download_rejects_invalid_results_without_fallback(
    tmp_context: WorkContext,
    provider: str,
    hook_result: object,
    error_type: type[Exception],
    message: str,
) -> None:
    """Reject malformed hook results with package and provider context."""
    r = _parse_hook_profile(provider)

    def hook() -> object:
        return hook_result

    with (
        mock.patch("fromager.overrides.find_override_method", return_value=hook),
        mock.patch.object(type(r), "_download") as fallback,
        pytest.raises(error_type, match=re.escape(message)) as exc_info,
    ):
        r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)

    assert f"test-pkg: '{provider}' download_source hook" in str(exc_info.value)
    fallback.assert_not_called()


@pytest.mark.parametrize(
    ("provider", "kind"),
    [
        ("hook-sdist", DownloadKind.prebuilt_wheel),
        ("hook-prebuilt", DownloadKind.sdist),
        ("hook-prebuilt", DownloadKind.tarball),
        ("hook-prebuilt", DownloadKind.git_checkout),
    ],
)
def test_hook_download_rejects_kind_incompatible_with_profile(
    tmp_context: WorkContext, provider: str, kind: DownloadKind
) -> None:
    """Do not relabel an explicit kind to fit the selected profile."""
    r = _parse_hook_profile(provider)

    def hook() -> DownloadedSource:
        return DownloadedSource(path=tmp_context.work_dir, kind=kind)

    with (
        mock.patch("fromager.overrides.find_override_method", return_value=hook),
        pytest.raises(ValueError, match=f"unsupported kind '{kind.value}'") as exc_info,
    ):
        r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)

    for allowed_kind in r.download_kinds:
        assert allowed_kind.value in str(exc_info.value)


@pytest.mark.parametrize(
    ("provider", "filename", "is_directory"),
    [
        ("hook-sdist", "checkout", True),
        ("hook-sdist", "source.tar.gz", True),
        ("hook-sdist", "source.tar.xz", False),
        ("hook-sdist", "test_pkg-1.2.3-py3-none-any.whl", False),
        ("hook-prebuilt", "test_pkg-1.2.3-py3-none-any.whl", True),
        ("hook-prebuilt", "source.tar.gz", False),
    ],
)
def test_hook_download_requires_kind_for_unsupported_legacy_paths(
    tmp_context: WorkContext, provider: str, filename: str, is_directory: bool
) -> None:
    """Require an explicit kind when a path cannot use the legacy default."""
    r = _parse_hook_profile(provider)
    path = tmp_context.work_dir / filename
    if is_directory:
        path.mkdir()
    else:
        path.touch()

    def hook() -> pathlib.Path:
        return path

    with (
        mock.patch("fromager.overrides.find_override_method", return_value=hook),
        pytest.raises(ValueError, match="Return DownloadedSource"),
    ):
        r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)


@pytest.mark.parametrize("provider", ["hook-sdist", "hook-prebuilt"])
def test_hook_download_uses_profile_default_when_hook_is_missing(
    tmp_context: WorkContext, provider: str
) -> None:
    """Select the correct download helper and destination without a hook."""
    r = _parse_hook_profile(provider)
    prebuilt = r.resolves_prebuilt_wheel
    url = _URL_WHEEL if prebuilt else _URL_SDIST
    destination = (
        tmp_context.wheels_prebuilt if prebuilt else tmp_context.sdists_downloads
    )
    expected = destination / url.rsplit("/", 1)[1]
    kind = DownloadKind.prebuilt_wheel if prebuilt else DownloadKind.sdist

    with (
        mock.patch("fromager.overrides.find_override_method", return_value=None),
        mock.patch("fromager.downloads.download_sdist", return_value=expected) as sdist,
        mock.patch("fromager.downloads.download_wheel", return_value=expected) as wheel,
    ):
        result = r.download(tmp_context, _REQ, _VERSION, url)

    if prebuilt:
        wheel.assert_called_once_with(destination_dir=destination, url=url)
        sdist.assert_not_called()
    else:
        sdist.assert_called_once_with(
            destination_dir=destination,
            url=url,
            destination_filename="test-pkg-1.2.3.tar.gz",
        )
        wheel.assert_not_called()
    assert result == DownloadedSource(path=expected, kind=kind)


def _fake_archive_download(
    *, destination_dir: pathlib.Path, url: str, destination_filename: str
) -> pathlib.Path:
    """Write a small archive in place of a network download."""
    path = destination_dir / destination_filename
    destination_dir.mkdir(parents=True, exist_ok=True)
    if destination_filename.endswith(".zip"):
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("pkg/setup.py", "")
    else:
        with tarfile.open(path, "w:gz") as tf:
            info = tarfile.TarInfo("pkg/setup.py")
            tf.addfile(info, io.BytesIO(b""))
    return path


@pytest.mark.parametrize(
    ("yaml_text", "url", "expected_name"),
    [
        pytest.param(
            """\
            source:
              provider: hook-sdist
              build_sdist: pep517
            """,
            _URL_GITHUB_TARBALL,
            "test-pkg-1.2.3.tar.gz",
            id="hook-sdist-tag-url",
        ),
        pytest.param(
            """\
            source:
              provider: pypi-download
              download_url: https://download.test/pkg-v{version}.tar.gz
              download_kind: sdist
            """,
            "https://download.test/pkg-v1.2.3.tar.gz",
            "test-pkg-1.2.3.tar.gz",
            id="pypi-download-prefixed-version",
        ),
        pytest.param(
            """\
            source:
              provider: pypi-sdist
            """,
            "https://pypi.test/packages/Test_Pkg-1.2.3.zip",
            "test-pkg-1.2.3.zip",
            id="pypi-sdist-zip",
        ),
    ],
)
def test_sdist_download_uses_standard_filename(
    tmp_context: WorkContext, yaml_text: str, url: str, expected_name: str
) -> None:
    """Save sdists so ``find_sdist()`` finds them by name and version."""
    r = _parse(yaml_text)

    with (
        mock.patch("fromager.overrides.find_override_method", return_value=None),
        mock.patch(
            "fromager.downloads.download_url", side_effect=_fake_archive_download
        ),
    ):
        result = r.download(tmp_context, _REQ, _VERSION, url)

    assert result == DownloadedSource(
        path=tmp_context.sdists_downloads / expected_name, kind=DownloadKind.sdist
    )
    found = finders.find_sdist(
        tmp_context, tmp_context.sdists_downloads, _REQ, str(_VERSION)
    )
    assert found == result.path


@pytest.mark.parametrize("provider", ["hook-sdist", "hook-prebuilt"])
def test_hook_download_chains_failure_without_fallback(
    tmp_context: WorkContext, provider: str
) -> None:
    """Preserve the hook failure and do not attempt a default download."""
    r = _parse_hook_profile(provider)
    cause = OSError("download failed")

    def hook() -> pathlib.Path:
        raise cause

    with (
        mock.patch("fromager.overrides.find_override_method", return_value=hook),
        mock.patch.object(type(r), "_download") as fallback,
        pytest.raises(
            RuntimeError, match=f"'{provider}' download_source hook failed"
        ) as exc_info,
    ):
        r.download(tmp_context, _REQ, _VERSION, _URL_SDIST)

    assert exc_info.value.__cause__ is cause
    fallback.assert_not_called()


def test_hook_prebuilt_download_fallback_accepts_valid_wheel(
    tmp_context: WorkContext,
) -> None:
    """Use wheel validation, rather than sdist validation, for a cached wheel."""
    path = tmp_context.wheels_prebuilt / "test_pkg-1.2.3-py3-none-any.whl"
    with WheelFile(path, "w") as wheel:
        wheel.writestr(
            f"{wheel.dist_info_path}/METADATA",
            "Metadata-Version: 2.1\nName: test-pkg\nVersion: 1.2.3\n",
        )
    r = HookPrebuiltResolver(
        provider="hook-prebuilt",
        index_url=pydantic.HttpUrl("https://index.test/simple"),
    )

    with mock.patch("fromager.overrides.find_override_method", return_value=None):
        result = r.download(tmp_context, _REQ, _VERSION, _URL_WHEEL)

    assert result == DownloadedSource(path=path, kind=DownloadKind.prebuilt_wheel)


@mock.patch("fromager.packagesettings._resolver.overrides.find_override_method")
def test_hook_resolver_supports_legacy_hook_signature(
    find_override_method: mock.Mock,
    tmp_context: WorkContext,
) -> None:
    """Legacy five-argument resolver hooks remain compatible."""
    provider = resolver.GenericProvider(version_source=lambda identifier: [])

    def legacy_hook(
        ctx: WorkContext,
        req: Requirement,
        include_sdists: bool,
        include_wheels: bool,
        sdist_server_url: str,
    ) -> resolver.BaseProvider:
        return provider

    find_override_method.return_value = legacy_hook
    resolver_model = HookSDistResolver(
        provider="hook-sdist", build_sdist=BuildSDist.tarball_build_dir
    )

    result = resolver_model.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    assert result is provider


def _find_hooks(
    hooks: dict[str, typing.Callable[..., typing.Any]],
) -> typing.Callable[[str, str], typing.Callable[..., typing.Any] | None]:
    """Return a ``find_override_method`` replacement for the given hooks."""

    def find(distname: str, method: str) -> typing.Callable[..., typing.Any] | None:
        return hooks.get(method)

    return find


@pytest.mark.parametrize(
    ("provider", "include_sdists", "ignore_platform", "kind"),
    [
        ("hook-sdist", True, True, DownloadKind.git_checkout),
        ("hook-prebuilt", False, False, DownloadKind.prebuilt_wheel),
    ],
)
def test_hook_resolver_uses_index_without_resolver_hook(
    tmp_context: WorkContext,
    provider: str,
    include_sdists: bool,
    ignore_platform: bool,
    kind: DownloadKind,
) -> None:
    """A download-only package resolves on ``index_url`` and downloads by hook."""
    r = _parse_hook_profile(provider)
    expected = DownloadedSource(path=tmp_context.work_dir / "artifact", kind=kind)

    def download_source() -> DownloadedSource:
        return expected

    with mock.patch(
        "fromager.overrides.find_override_method",
        side_effect=_find_hooks({"download_source": download_source}),
    ):
        p = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)
        result = r.download(tmp_context, _REQ, _VERSION, _URL_WHEEL)

    assert isinstance(p, resolver.PyPIProvider)
    assert p.sdist_server_url == "https://index.test/simple"
    assert p.include_sdists is include_sdists
    assert p.include_wheels is True
    assert p.ignore_platform is ignore_platform
    assert p.req_type is _REQ_TYPE
    assert result is expected


@pytest.mark.parametrize("provider", ["hook-sdist", "hook-prebuilt"])
@pytest.mark.parametrize("has_download_hook", [True, False])
def test_hook_resolver_prefers_resolver_hook(
    tmp_context: WorkContext,
    provider: str,
    has_download_hook: bool,
) -> None:
    """Use the resolver hook whether or not a download hook exists."""
    r = _parse_hook_profile(provider)
    hook_provider = resolver.GenericProvider(version_source=lambda identifier: [])

    def get_resolver_provider() -> resolver.BaseProvider:
        return hook_provider

    hooks: dict[str, typing.Callable[..., typing.Any]] = {
        "get_resolver_provider": get_resolver_provider
    }
    if has_download_hook:
        hooks["download_source"] = lambda: None

    with mock.patch(
        "fromager.overrides.find_override_method", side_effect=_find_hooks(hooks)
    ):
        result = r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    assert result is hook_provider


@pytest.mark.parametrize(
    ("provider", "suggested"),
    [("hook-sdist", "pypi-sdist"), ("hook-prebuilt", "pypi-prebuilt")],
)
@mock.patch("fromager.packagesettings._resolver.resolver.PyPIProvider")
@mock.patch(
    "fromager.packagesettings._resolver.overrides.find_override_method",
    return_value=None,
)
def test_hook_resolver_requires_a_hook(
    find_override_method: mock.Mock,
    pypi_provider: mock.Mock,
    tmp_context: WorkContext,
    provider: str,
    suggested: str,
) -> None:
    """A package with neither hook fails and points to the plain profile."""
    r = _parse_hook_profile(provider)

    with pytest.raises(
        ValueError,
        match=f"get_resolver_provider or download_source.*'{suggested}'",
    ):
        r.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    assert find_override_method.call_args_list == [
        mock.call(_REQ.name, "get_resolver_provider"),
        mock.call(_REQ.name, "download_source"),
    ]
    pypi_provider.assert_not_called()


@mock.patch("fromager.packagesettings._resolver.overrides.find_override_method")
def test_hook_resolver_rejects_invalid_provider(
    find_override_method: mock.Mock,
    tmp_context: WorkContext,
) -> None:
    """Reject values that are not Fromager resolver providers."""

    def hook(
        ctx: WorkContext,
        req: Requirement,
        include_sdists: bool,
        include_wheels: bool,
        sdist_server_url: str,
        req_type: RequirementType | None = None,
        ignore_platform: bool = False,
    ) -> object:
        return object()

    find_override_method.return_value = hook
    resolver_model = HookPrebuiltResolver(
        provider="hook-prebuilt",
        index_url=pydantic.HttpUrl("https://index.test/simple"),
    )

    with pytest.raises(
        TypeError,
        match=r"expected fromager\.resolver\.BaseProvider",
    ):
        resolver_model.resolver_provider(tmp_context, _REQ, _REQ_TYPE)


@mock.patch("fromager.packagesettings._resolver.overrides.find_override_method")
def test_hook_resolver_chains_hook_exception(
    find_override_method: mock.Mock,
    tmp_context: WorkContext,
) -> None:
    """Add resolver context while preserving the hook exception as the cause."""

    def hook(
        ctx: WorkContext,
        req: Requirement,
        include_sdists: bool,
        include_wheels: bool,
        sdist_server_url: str,
        req_type: RequirementType | None = None,
        ignore_platform: bool = False,
    ) -> resolver.BaseProvider:
        raise ValueError("hook failure")

    find_override_method.return_value = hook
    resolver_model = HookSDistResolver(
        provider="hook-sdist", build_sdist=BuildSDist.tarball_build_dir
    )

    with pytest.raises(RuntimeError, match="hook-sdist") as exc_info:
        resolver_model.resolver_provider(tmp_context, _REQ, _REQ_TYPE)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert str(exc_info.value.__cause__) == "hook failure"


# -- Discriminated union validation -------------------------------------------


@pytest.mark.parametrize(
    "profile_yaml",
    [
        TestPyPISDistResolver.YAML,
        TestPyPIDownloadResolver.YAML,
        TestPyPIGitResolver.YAML,
        TestVersionMapGitResolver.YAML,
        TestGitHubTagDownloadResolver.YAML,
        TestGitHubTagCloneResolver.YAML,
        TestGitLabTagDownloadResolver.YAML,
        TestGitLabTagCloneResolver.YAML,
        TestHookSDistResolver.YAML,
    ],
    ids=[
        "pypi-sdist",
        "pypi-download",
        "pypi-git",
        "versionmap-git",
        "github-tag-download",
        "github-tag-git",
        "gitlab-tag-download",
        "gitlab-tag-git",
        "hook-sdist",
    ],
)
def test_source_profiles_accept_build_sdist_hook(profile_yaml: str) -> None:
    """Allow source profiles to select a build hook independently of acquisition."""
    data = yaml.safe_load(textwrap.dedent(profile_yaml))
    data["source"]["build_sdist"] = "hook"

    source = _SourceWrapper.model_validate(data).source

    assert source.build_sdist is BuildSDist.hook


@pytest.mark.parametrize(
    "profile_yaml",
    [
        TestPyPIPrebuiltResolver.YAML,
        TestHookPrebuiltResolver.YAML,
        TestNotAvailableResolver.YAML,
    ],
    ids=["pypi-prebuilt", "hook-prebuilt", "not-available"],
)
def test_non_source_profiles_reject_build_sdist_hook(profile_yaml: str) -> None:
    """Prebuilt and unavailable profiles cannot select an sdist build hook."""
    data = yaml.safe_load(textwrap.dedent(profile_yaml))
    data["source"]["build_sdist"] = "hook"

    with pytest.raises(pydantic.ValidationError, match="build_sdist"):
        _SourceWrapper.model_validate(data)


def test_invalid_provider() -> None:
    with pytest.raises(pydantic.ValidationError):
        _parse("""\
            source:
              provider: nonexistent
        """)


def test_missing_provider() -> None:
    with pytest.raises(pydantic.ValidationError):
        _parse("""\
            source:
              index_url: https://pypi.test/simple
        """)


# -- DownloadedSource ---------------------------------------------------------


def test_downloaded_source_is_frozen() -> None:
    ds = DownloadedSource(
        path=pathlib.Path("/tmp/test.tar.gz"), kind=DownloadKind.sdist
    )
    assert ds.path == pathlib.Path("/tmp/test.tar.gz")
    assert ds.kind is DownloadKind.sdist
    with pytest.raises(dataclasses.FrozenInstanceError):
        ds.path = pathlib.Path("/other")  # type: ignore[misc]
