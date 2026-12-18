import datetime
import pathlib
import subprocess
import sys
import tarfile
import zipfile
from unittest.mock import Mock, PropertyMock, patch

import pydantic
import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from fromager import build_environment, context, packagesettings, resolver, sources
from fromager.candidate import Cooldown
from fromager.requirements_file import RequirementType


def test_get_source_provider_uses_configured_source_resolver(
    tmp_context: context.WorkContext,
) -> None:
    """Use the configured source resolver instead of legacy hooks."""
    req = Requirement("test-pkg")
    provider = Mock(spec=resolver.BaseProvider)
    source_resolver = Mock()
    source_resolver.resolver_provider.return_value = provider
    source_resolver.min_release_age = None

    with (
        patch.object(
            packagesettings.PackageBuildInfo,
            "source_resolver",
            new_callable=PropertyMock,
            return_value=source_resolver,
        ),
        patch("fromager.sources.overrides.find_and_invoke") as find_and_invoke,
    ):
        result = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url="https://caller.test/simple",
        )

    assert result is provider
    source_resolver.resolver_provider.assert_called_once_with(
        tmp_context,
        req,
        None,
    )
    find_and_invoke.assert_not_called()


def test_get_source_provider_uses_pypi_sdist_source_resolver(
    tmp_context: context.WorkContext,
) -> None:
    """Configure a PyPI sdist provider from the source resolver settings."""
    req = Requirement("test-pkg")
    source_resolver = packagesettings.PyPISDistResolver(
        provider="pypi-sdist",
        index_url=pydantic.HttpUrl("https://pypi.test/simple"),
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        provider = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url="https://caller.test/simple",
        )

    assert isinstance(provider, resolver.PyPIProvider)
    assert provider.include_sdists is True
    assert provider.include_wheels is False
    assert provider.sdist_server_url == "https://pypi.test/simple"


@pytest.mark.parametrize(
    ("sdist_server_url", "warns"),
    [
        ("https://caller.test/simple", True),
        (resolver.PYPI_SERVER_URL, False),
        (f"{resolver.PYPI_SERVER_URL}/", False),
    ],
)
def test_get_source_provider_warns_about_ignored_url(
    tmp_context: context.WorkContext,
    caplog: pytest.LogCaptureFixture,
    sdist_server_url: str,
    warns: bool,
) -> None:
    """Warn when a configured source resolver ignores a non-PyPI caller URL."""
    req = Requirement("test-pkg")
    source_resolver = packagesettings.PyPISDistResolver(
        provider="pypi-sdist",
        index_url=pydantic.HttpUrl("https://pypi.test/simple"),
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url=sdist_server_url,
        )

    assert ("ignoring index URL" in caplog.text) is warns


@patch("fromager.packagesettings._resolver.overrides.find_override_method")
def test_get_source_provider_hook_uses_profile_url_and_applies_cooldown(
    find_override_method: Mock,
    tmp_context: context.WorkContext,
) -> None:
    """Hook providers receive the profile URL and centralized cooldown."""
    req = Requirement("test-pkg")
    initial_cooldown = Cooldown(min_age=datetime.timedelta(days=1))
    provider = resolver.GenericProvider(
        version_source=lambda identifier: [],
        cooldown=initial_cooldown,
    )
    captured: dict[str, object] = {}

    def hook(
        ctx: context.WorkContext,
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
    tmp_context.cooldown = Cooldown(min_age=datetime.timedelta(days=7))
    source_resolver = packagesettings.HookSDistResolver(
        provider="hook-sdist",
        build_sdist=packagesettings.BuildSDist.tarball_build_dir,
        index_url=pydantic.HttpUrl("https://profile.test/simple"),
        min_release_age=14,
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        result = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url="https://caller.test/simple",
            req_type=RequirementType.INSTALL,
        )

    assert result is provider
    assert captured == {
        "ctx": tmp_context,
        "req": req,
        "include_sdists": True,
        "include_wheels": False,
        "sdist_server_url": "https://profile.test/simple",
        "req_type": RequirementType.INSTALL,
        "ignore_platform": False,
    }
    assert result.cooldown is not initial_cooldown
    assert result.cooldown is not None
    assert result.cooldown.min_age == datetime.timedelta(days=14)


@patch("fromager.packagesettings._resolver.overrides.find_override_method")
def test_get_source_provider_download_only_hook_uses_index_and_cooldown(
    find_override_method: Mock,
    tmp_context: context.WorkContext,
) -> None:
    """A package with only a download hook resolves on the profile index."""
    req = Requirement("test-pkg")

    def download_source() -> pathlib.Path:
        return tmp_context.work_dir / "test-pkg-1.0.tar.gz"

    find_override_method.side_effect = lambda distname, method: (
        download_source if method == "download_source" else None
    )
    tmp_context.cooldown = Cooldown(min_age=datetime.timedelta(days=7))
    source_resolver = packagesettings.HookSDistResolver(
        provider="hook-sdist",
        build_sdist=packagesettings.BuildSDist.tarball_build_dir,
        index_url=pydantic.HttpUrl("https://profile.test/simple"),
        min_release_age=14,
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        result = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
            req_type=RequirementType.INSTALL,
        )

    assert isinstance(result, resolver.PyPIProvider)
    assert result.sdist_server_url == "https://profile.test/simple"
    assert result.cooldown is not None
    assert result.cooldown.min_age == datetime.timedelta(days=14)


def test_get_source_provider_forwards_req_type_to_source_resolver(
    tmp_context: context.WorkContext,
) -> None:
    """Forward req_type to the source resolver provider."""
    req = Requirement("test-pkg")
    source_resolver = packagesettings.PyPISDistResolver(
        provider="pypi-sdist",
        index_url=pydantic.HttpUrl("https://pypi.test/simple"),
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        provider = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
            req_type=RequirementType.INSTALL,
        )

    assert isinstance(provider, resolver.PyPIProvider)
    assert provider.req_type is RequirementType.INSTALL


def test_get_source_provider_source_resolver_inherits_global_cooldown(
    tmp_context: context.WorkContext,
) -> None:
    """Source resolver with no per-package cooldown inherits the global one."""
    req = Requirement("test-pkg")
    global_cooldown = Cooldown(min_age=datetime.timedelta(days=7))
    tmp_context.cooldown = global_cooldown

    source_resolver = packagesettings.PyPISDistResolver(
        provider="pypi-sdist",
        index_url=pydantic.HttpUrl("https://pypi.test/simple"),
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        provider = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
        )

    assert provider.cooldown is global_cooldown


def test_get_source_provider_source_resolver_zero_disables_cooldown(
    tmp_context: context.WorkContext,
) -> None:
    """Source resolver with min_release_age=0 disables the global cooldown."""
    req = Requirement("test-pkg")
    tmp_context.cooldown = Cooldown(min_age=datetime.timedelta(days=7))

    source_resolver = packagesettings.PyPISDistResolver(
        provider="pypi-sdist",
        index_url=pydantic.HttpUrl("https://pypi.test/simple"),
        min_release_age=0,
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        provider = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
        )

    assert provider.cooldown is None


def test_get_source_provider_source_resolver_toplevel_pin_bypasses_cooldown(
    tmp_context: context.WorkContext,
) -> None:
    """Top-level == pin disables cooldown even with a source resolver."""
    req = Requirement("test-pkg==1.0")
    tmp_context.cooldown = Cooldown(min_age=datetime.timedelta(days=7))

    source_resolver = packagesettings.PyPISDistResolver(
        provider="pypi-sdist",
        index_url=pydantic.HttpUrl("https://pypi.test/simple"),
        min_release_age=14,
    )

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        provider = sources.get_source_provider(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
            req_type=RequirementType.TOP_LEVEL,
        )

    assert provider.cooldown is None


@patch("fromager.resolver.find_all_matching_from_provider")
def test_resolve_source_uses_configured_source_resolver(
    find_all_matching_from_provider: Mock,
    tmp_context: context.WorkContext,
) -> None:
    """Resolve versions through a configured source resolver provider."""
    req = Requirement("test-pkg>=1.0")
    provider = Mock(spec=resolver.BaseProvider)
    source_resolver = Mock()
    source_resolver.resolver_provider.return_value = provider
    source_resolver.min_release_age = None
    find_all_matching_from_provider.return_value = [("url", Version("1.0"))]

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        url, version = sources.resolve_source(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
        )

    assert (url, version) == ("url", Version("1.0"))
    find_all_matching_from_provider.assert_called_once_with(
        provider,
        req,
        max_age_cutoff=None,
    )


@patch("fromager.resolver.find_all_matching_from_provider")
def test_resolve_source_does_not_check_build_sdist_hook(
    find_all_matching_from_provider: Mock,
    tmp_context: context.WorkContext,
) -> None:
    """Resolve without the selected sdist hook, so a download-only step works."""
    ps = packagesettings.PackageSettings.from_string(
        "test-pkg", "source:\n  provider: pypi-sdist\n  build_sdist: hook\n"
    )
    tmp_context.settings._package_settings[ps.name] = ps
    req = Requirement("test-pkg>=1.0")
    find_all_matching_from_provider.return_value = [("url", Version("1.0"))]

    with patch("fromager.overrides.find_override_method", return_value=None):
        url, version = sources.resolve_source(
            ctx=tmp_context,
            req=req,
            sdist_server_url=resolver.PYPI_SERVER_URL,
        )

    assert (url, version) == ("url", Version("1.0"))


@patch("fromager.resolver.find_all_matching_from_provider")
@patch("fromager.downloads.download_sdist")
def test_resolve_source_from_settings(
    download_sdist: Mock,
    find_all_matching_from_provider: Mock,
    testdata_context: context.WorkContext,
) -> None:
    find_all_matching_from_provider.return_value = [("url", Version("42.1.2"))]
    download_sdist.return_value = pathlib.Path("filename.zip")
    req = Requirement("test_pkg==42.1.2")
    sdist_server_url = "https://sdist.test/egg"

    url, version = sources.resolve_source(
        ctx=testdata_context, req=req, sdist_server_url=sdist_server_url
    )

    assert url == "url"
    assert version == Version("42.1.2")

    sources.default_download_source(
        testdata_context,
        req,
        Version("42.1.2"),
        "url",
        testdata_context.sdists_downloads,
    )

    download_sdist.assert_called_with(
        destination_dir=testdata_context.sdists_downloads,
        url="https://egg.test/test-pkg/v42.1.2.tar.gz",
        destination_filename="test-pkg-42.1.2.tar.gz",
    )


@patch("fromager.resolver.find_all_matching_from_provider")
@patch("fromager.downloads.download_sdist")
@patch.multiple(
    packagesettings.PackageBuildInfo,
    resolver_include_sdists=False,
    resolver_include_wheels=True,
    resolver_sdist_server_url=Mock(return_value="url"),
)
def test_resolve_source_with_predefined_resolve_dist(
    download_sdist: Mock,
    find_all_matching_from_provider: Mock,
    tmp_context: context.WorkContext,
) -> None:
    find_all_matching_from_provider.return_value = [("url", Version("1.0"))]
    download_sdist.return_value = pathlib.Path("filename")
    req = Requirement("foo==1.0")

    url, version = sources.resolve_source(
        ctx=tmp_context, req=req, sdist_server_url=resolver.PYPI_SERVER_URL
    )

    # Verify we got the expected result
    assert url == "url"
    assert version == Version("1.0")


@patch("logging.Logger.warning")
@patch("fromager.sources._apply_patch")
def test_patch_sources_apply_unversioned_and_versioned(
    apply_patch: Mock,
    warning: Mock,
    tmp_path: pathlib.Path,
    testdata_context: context.WorkContext,
) -> None:
    source_root_dir = tmp_path / "test_pkg-1.0.2"
    source_root_dir.mkdir()

    sources.patch_source(
        ctx=testdata_context,
        source_root_dir=source_root_dir,
        req=Requirement("test-pkg==1.0.2"),
        version=Version("1.0.2"),
    )
    assert apply_patch.call_count == 5
    warning.assert_not_called()

    apply_patch.reset_mock()
    source_root_dir = tmp_path / "test_pkg-1.0.1"
    source_root_dir.mkdir()

    sources.patch_source(
        ctx=testdata_context,
        source_root_dir=source_root_dir,
        req=Requirement("test-pkg==1.0.1"),
        version=Version("1.0.1"),
    )
    assert apply_patch.call_count == 2
    warning.assert_not_called()

    apply_patch.reset_mock()
    source_root_dir = tmp_path / "test_other_pkg-1.0.1"
    source_root_dir.mkdir()

    sources.patch_source(
        ctx=testdata_context,
        source_root_dir=source_root_dir,
        req=Requirement("test-other-pkg==1.0.1"),
        version=Version("1.0.1"),
    )
    assert apply_patch.call_count == 0
    warning.assert_called_once()


@patch("fromager.sources._apply_patch")
def test_patch_sources_apply_only_unversioned(
    apply_patch: Mock,
    tmp_path: pathlib.Path,
    tmp_context: context.WorkContext,
) -> None:
    patches_dir = tmp_path / "patches_dir"
    patches_dir.mkdir()
    tmp_context.settings.patches_dir = patches_dir

    deepspeed_version_patch = patches_dir / "deepspeed-0.5.0"
    deepspeed_version_patch.mkdir()
    version_patch_file = deepspeed_version_patch / "deepspeed-0.5.0.patch"
    version_patch_file.write_text("This is a test patch")

    deepspeed_unversioned_patch = patches_dir / "deepspeed"
    deepspeed_unversioned_patch.mkdir()
    unversioned_patch_file = deepspeed_unversioned_patch / "deepspeed-update.patch"
    unversioned_patch_file.write_text("This is a test patch")

    source_root_dir = tmp_path / "deepspeed-0.5.0"
    source_root_dir.mkdir()

    req = Requirement("deepspeed")

    sources.patch_source(
        ctx=tmp_context,
        source_root_dir=source_root_dir,
        req=req,
        version=Version("0.6.0"),
    )
    apply_patch.assert_called_once_with(req, unversioned_patch_file, source_root_dir)


@pytest.mark.parametrize(
    "pkg,version_str,url,expected_filename",
    [
        (
            "mlserver-sklearn==1.6.0",
            "1.6.0",
            "https://github.test/SeldonIO/MLServer/archive/refs/tags/1.6.0.tar.gz",
            "mlserver_sklearn-1.6.0.tar.gz",
        ),
        (
            "some-pkg==2.0",
            "2.0",
            "https://github.test/owner/repo/archive/refs/tags/v2.0.zip",
            "some_pkg-2.0.zip",
        ),
    ],
)
@patch("fromager.downloads.download_sdist")
def test_default_download_source_no_destination_filename(
    download_sdist: Mock,
    tmp_context: context.WorkContext,
    pkg: str,
    version_str: str,
    url: str,
    expected_filename: str,
) -> None:
    """When no destination_filename is configured, use PEP 625 normalized name."""
    req = Requirement(pkg)
    version = Version(version_str)

    sources.default_download_source(
        tmp_context, req, version, url, tmp_context.sdists_downloads
    )

    download_sdist.assert_called_with(
        destination_dir=tmp_context.sdists_downloads,
        url=url,
        destination_filename=expected_filename,
    )


@patch("fromager.sources.vendor_rust.vendor_rust")
@patch("fromager.sources.pyproject.apply_project_override")
@patch("fromager.sources.patch_source")
def test_prepare_new_source_uses_build_dir_for_vendor_rust(
    patch_source: Mock,
    apply_project_override: Mock,
    vendor_rust: Mock,
    tmp_path: pathlib.Path,
    testdata_context: context.WorkContext,
) -> None:
    """Verify vendor_rust is called with build_dir, not source_root_dir.

    This tests the fix for issue #954: packages using build_dir option
    for alternative pyproject.toml location should vendor Rust code
    in the correct directory.
    """
    source_root_dir = tmp_path / "test_pkg-1.0.0"
    source_root_dir.mkdir()
    req = Requirement("test-pkg==1.0.0")
    version = Version("1.0.0")

    sources.prepare_new_source(
        ctx=testdata_context,
        req=req,
        source_root_dir=source_root_dir,
        version=version,
    )

    vendor_rust.assert_called_once_with(req, source_root_dir / "python")


@patch("fromager.sources.vendor_rust.vendor_rust")
@patch("fromager.sources.pyproject.apply_project_override")
@patch("fromager.sources.patch_source")
def test_prepare_new_source_uses_source_root_when_no_build_dir(
    patch_source: Mock,
    apply_project_override: Mock,
    vendor_rust: Mock,
    tmp_path: pathlib.Path,
    tmp_context: context.WorkContext,
) -> None:
    """Verify vendor_rust uses source_root_dir when no build_dir is set."""
    source_root_dir = tmp_path / "some_pkg-1.0.0"
    source_root_dir.mkdir()
    req = Requirement("some-pkg==1.0.0")
    version = Version("1.0.0")

    sources.prepare_new_source(
        ctx=tmp_context,
        req=req,
        source_root_dir=source_root_dir,
        version=version,
    )

    vendor_rust.assert_called_once_with(req, source_root_dir)


@pytest.mark.parametrize(
    "dist_name,version_string,sdist_filename,okay",
    [
        ("mypkg", "1.2", "mypkg-1.2.tar.gz", True),
        ("mypkg", "1.2", "unknown-1.2.tar.gz", False),
        ("mypkg", "1.2", "mypkg-1.2.1.tar.gz", False),
        ("oslo.messaging", "14.7.0", "oslo.messaging-14.7.0.tar.gz", True),
        ("cython", "3.0.10", "Cython-3.0.10.tar.gz", True),
        # parse_sdist_filename() accepts a dash in the name
        ("fromage_test", "9.9.9", "fromage-test-9.9.9.tar.gz", True),
        ("fromage-test", "9.9.9", "fromage-test-9.9.9.tar.gz", True),
        ("fromage_test", "9.9.9", "fromage_test-9.9.9.tar.gz", True),
        ("ruamel-yaml", "0.18.6", "ruamel.yaml-0.18.6.tar.gz", True),
    ],
)
def test_validate_sdist_file(
    dist_name: str, version_string: str, sdist_filename: pathlib.Path, okay: bool
) -> None:
    req = Requirement(dist_name)
    version = Version(version_string)
    sdist_file = pathlib.Path(sdist_filename)
    if okay:
        sources.validate_sdist_filename(req, version, sdist_file)
    else:
        with pytest.raises(ValueError):
            sources.validate_sdist_filename(req, version, sdist_file)


# read header of Python executable
with open(sys.executable, "rb") as _f:
    _EXEC_HEADER = _f.read(8)


@pytest.mark.parametrize(
    "filename,content,hit",
    [
        ("test.py", b"#!/usr/bin/python", False),
        ("test.so", b"ignore", True),
        ("test", _EXEC_HEADER, True),
        # assume that packages do not disguise compiled code as .py files.
        # A malicious actor can use more elaborate tricks to hide bad code.
        ("test.py", _EXEC_HEADER, False),
        # ar archive (static library)
        ("libfoo.a", b"!<arch>\n", True),
        # thin ar archive
        ("libfoo.a", b"!<thin>\n", True),
        # Mach-O little-endian
        ("test", b"\xcf\xfa\xed\xfe", True),
        ("test", b"\xce\xfa\xed\xfe", True),
    ],
)
def test_scan_compiled_extensions(
    filename: str, content: bytes, hit: bool, tmp_path: pathlib.Path
) -> None:
    filepath = tmp_path / filename
    with filepath.open("wb") as f:
        f.write(content)
    matches = sources.scan_compiled_extensions(tmp_path)
    if hit:
        assert matches == [pathlib.Path(filename)]
    else:
        assert matches == []


def test_scan_compiled_extensions_broken_symlink(tmp_path: pathlib.Path) -> None:
    """Verify broken symlinks are skipped without raising an error."""
    broken_link = tmp_path / "broken_link"
    broken_link.symlink_to(tmp_path / "nonexistent_target")
    matches = sources.scan_compiled_extensions(tmp_path)
    assert matches == []


def test_write_read_build_meta_roundtrip(tmp_path: pathlib.Path) -> None:
    req = Requirement("numpy==1.0")
    source_filename = tmp_path / "numpy-1.0.tar.gz"

    meta_file = sources.write_build_meta(tmp_path, req, source_filename, Version("1.0"))

    assert meta_file == tmp_path / "build-meta.json"
    assert meta_file.is_file()

    meta = sources.read_build_meta(tmp_path)

    assert meta["req"] == "numpy==1.0"
    assert meta["source-filename"] == str(source_filename)
    assert meta["version"] == "1.0"


def test_ensure_pkg_info_creates_stub_when_missing(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    sdist_root = tmp_path / "pkg-1.0"
    sdist_root.mkdir()

    result = sources.ensure_pkg_info(
        ctx=tmp_context,
        req=Requirement("pkg==1.0"),
        version=Version("1.0"),
        sdist_root_dir=sdist_root,
    )

    assert result is False
    pkg_info = sdist_root / "PKG-INFO"
    assert pkg_info.is_file()
    content = pkg_info.read_text()
    assert "Name: pkg" in content
    assert "Version: 1.0" in content


def test_ensure_pkg_info_returns_true_when_exists(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    sdist_root = tmp_path / "pkg-1.0"
    sdist_root.mkdir()
    (sdist_root / "PKG-INFO").write_text("existing content")

    result = sources.ensure_pkg_info(
        ctx=tmp_context,
        req=Requirement("pkg==1.0"),
        version=Version("1.0"),
        sdist_root_dir=sdist_root,
    )

    assert result is True


def test_ensure_pkg_info_does_not_overwrite_existing(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    sdist_root = tmp_path / "pkg-1.0"
    sdist_root.mkdir()
    pkg_info = sdist_root / "PKG-INFO"
    pkg_info.write_text("existing content")

    sources.ensure_pkg_info(
        ctx=tmp_context,
        req=Requirement("pkg==1.0"),
        version=Version("1.0"),
        sdist_root_dir=sdist_root,
    )

    assert pkg_info.read_text() == "existing content"


def test_ensure_pkg_info_creates_in_both_dirs(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    sdist_root = tmp_path / "pkg-1.0"
    sdist_root.mkdir()
    build_dir = tmp_path / "pkg-1.0" / "python"
    build_dir.mkdir()

    result = sources.ensure_pkg_info(
        ctx=tmp_context,
        req=Requirement("pkg==1.0"),
        version=Version("1.0"),
        sdist_root_dir=sdist_root,
        build_dir=build_dir,
    )

    assert result is False
    assert (sdist_root / "PKG-INFO").is_file()
    assert (build_dir / "PKG-INFO").is_file()


@patch("fromager.overrides.find_override_method")
def test_get_source_type_override_via_download_source(
    mock_find: Mock,
    tmp_context: context.WorkContext,
) -> None:
    mock_find.side_effect = lambda name, method: (
        (lambda: None) if method == "download_source" else None
    )
    req = Requirement("pkg==1.0")
    result = sources.get_source_type(tmp_context, req)

    assert result == sources.SourceType.OVERRIDE


@patch("fromager.overrides.find_override_method")
def test_get_source_type_override_via_resolver_provider(
    mock_find: Mock,
    tmp_context: context.WorkContext,
) -> None:
    mock_find.side_effect = lambda name, method: (
        (lambda: None) if method == "get_resolver_provider" else None
    )
    req = Requirement("pkg==1.0")
    result = sources.get_source_type(tmp_context, req)

    assert result == sources.SourceType.OVERRIDE


@patch("fromager.overrides.find_override_method", return_value=None)
def test_get_source_type_override_via_download_source_url(
    mock_find: Mock,
    tmp_context: context.WorkContext,
) -> None:
    with patch.object(
        type(tmp_context.package_build_info(Requirement("pkg==1.0"))),
        "download_source_url",
        return_value="https://pkg.test/pkg-1.0.tar.gz",
    ):
        req = Requirement("pkg==1.0")
        result = sources.get_source_type(tmp_context, req)

    assert result == sources.SourceType.OVERRIDE


@patch("fromager.overrides.find_override_method", return_value=None)
def test_get_source_type_sdist(
    mock_find: Mock,
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    result = sources.get_source_type(tmp_context, req)

    assert result == sources.SourceType.SDIST


def test_get_source_type_configured_git_is_override(
    tmp_context: context.WorkContext,
) -> None:
    """A configured Git source must not be labeled as an sdist."""
    ps = packagesettings.PackageSettings.from_string(
        "pkg",
        "source:\n"
        "  provider: github-tag-git\n"
        "  project_url: https://github.test/org/pkg\n",
    )
    tmp_context.settings._package_settings[ps.name] = ps

    result = sources.get_source_type(tmp_context, Requirement("pkg==1.0"))

    assert result == sources.SourceType.OVERRIDE


def test_get_source_type_configured_pypi_sdist_is_override(
    tmp_context: context.WorkContext,
) -> None:
    """The legacy label identifies configured routing, not artifact kind."""
    ps = packagesettings.PackageSettings.from_string(
        "pkg", "source:\n  provider: pypi-sdist\n"
    )
    tmp_context.settings._package_settings[ps.name] = ps

    result = sources.get_source_type(tmp_context, Requirement("pkg==1.0"))

    assert result == sources.SourceType.OVERRIDE


def test_unpack_source_tar_gz(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    req = Requirement("mypkg==1.0")
    version = Version("1.0")
    inner_dir = "mypkg-1.0"

    tar_path = tmp_path / "mypkg-1.0.tar.gz"
    content_dir = tmp_path / "tar_content" / inner_dir
    content_dir.mkdir(parents=True)
    (content_dir / "setup.py").write_text("# setup")
    with tarfile.open(tar_path, "w:gz") as t:
        t.add(content_dir.parent / inner_dir, arcname=inner_dir)

    result, is_new = sources.unpack_source(
        ctx=tmp_context, req=req, version=version, source_filename=tar_path
    )

    assert is_new is True
    assert result.name == inner_dir
    assert (result / "setup.py").is_file()


def test_unpack_source_zip(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    req = Requirement("mypkg==1.0")
    version = Version("1.0")
    inner_dir = "mypkg-1.0"

    zip_path = tmp_path / "mypkg-1.0.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"{inner_dir}/setup.py", "# setup")

    result, is_new = sources.unpack_source(
        ctx=tmp_context, req=req, version=version, source_filename=zip_path
    )

    assert is_new is True
    assert result.name == inner_dir
    assert (result / "setup.py").is_file()


def test_unpack_source_unknown_extension(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    req = Requirement("mypkg==1.0")
    version = Version("1.0")
    bad_file = tmp_path / "mypkg-1.0.fake"
    bad_file.write_text("bad")

    with pytest.raises(ValueError):
        sources.unpack_source(
            ctx=tmp_context, req=req, version=version, source_filename=bad_file
        )


@pytest.mark.parametrize("cleanup", [True, False])
def test_unpack_source_rejects_directory_before_cleanup(
    tmp_context: context.WorkContext,
    cleanup: bool,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    tmp_context.cleanup = cleanup
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    (checkout / "keep.txt").write_text("original")

    with pytest.raises(ValueError, match="is a directory, not a source archive"):
        sources.unpack_source(
            ctx=tmp_context, req=req, version=version, source_filename=checkout
        )

    assert (checkout / "keep.txt").read_text() == "original"


def test_unpack_source_rejects_archive_path_through_cleanup_dir(
    tmp_context: context.WorkContext,
) -> None:
    """A path using the soon-to-be-deleted directory stops working after cleanup."""
    unpack_dir = tmp_context.work_dir / "pkg-1.0"
    unpack_dir.mkdir()
    archive = tmp_context.work_dir / "pkg-1.0.tar.gz"
    archive.write_bytes(b"original archive")
    source_path = unpack_dir / ".." / archive.name

    with pytest.raises(ValueError, match="overlaps"):
        sources.unpack_source(
            ctx=tmp_context,
            req=Requirement("pkg==1.0"),
            version=Version("1.0"),
            source_filename=source_path,
        )

    assert unpack_dir.is_dir()
    assert archive.read_bytes() == b"original archive"


def test_unpack_source_rejects_symlink_into_cleanup_dir(
    tmp_context: context.WorkContext,
) -> None:
    """Reject an external symlink whose archive target would be deleted."""
    unpack_dir = tmp_context.work_dir / "pkg-1.0"
    unpack_dir.mkdir()
    archive = unpack_dir / "pkg-1.0.tar.gz"
    archive.write_bytes(b"original archive")
    source_path = tmp_context.work_dir / "pkg-1.0.tar.gz"
    source_path.symlink_to(archive)

    with pytest.raises(ValueError, match="overlaps"):
        sources.unpack_source(
            ctx=tmp_context,
            req=Requirement("pkg==1.0"),
            version=Version("1.0"),
            source_filename=source_path,
        )

    assert archive.read_bytes() == b"original archive"


def test_unpack_source_replaces_existing_tree_from_external_archive(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Keep the normal cleanup path for an archive outside the work tree."""
    unpack_dir = tmp_context.work_dir / "pkg-1.0"
    unpack_dir.mkdir()
    (unpack_dir / "stale.txt").write_text("old output")
    content_dir = tmp_path / "content" / "pkg-1.0"
    content_dir.mkdir(parents=True)
    (content_dir / "setup.py").write_text("# setup")
    archive = tmp_path / "pkg-1.0.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(content_dir, arcname=content_dir.name)

    source_root, is_new = sources.unpack_source(
        ctx=tmp_context,
        req=Requirement("pkg==1.0"),
        version=Version("1.0"),
        source_filename=archive,
    )

    assert is_new is True
    assert source_root == unpack_dir / "pkg-1.0"
    assert (source_root / "setup.py").read_text() == "# setup"
    assert not (unpack_dir / "stale.txt").exists()
    assert archive.is_file()


def test_unpack_source_renames_mismatched_dir(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    req = Requirement("My-Pkg==1.0")
    version = Version("1.0")
    archive_inner = "My-Pkg-1.0"
    expected_name = "my_pkg-1.0"

    tar_path = tmp_path / "My-Pkg-1.0.tar.gz"
    content_dir = tmp_path / "tar_content" / archive_inner
    content_dir.mkdir(parents=True)
    (content_dir / "setup.py").write_text("# setup")
    with tarfile.open(tar_path, "w:gz") as t:
        t.add(content_dir.parent / archive_inner, arcname=archive_inner)

    result, is_new = sources.unpack_source(
        ctx=tmp_context, req=req, version=version, source_filename=tar_path
    )

    assert is_new is True
    assert result.name == expected_name


def test_unpack_source_reuse_when_no_cleanup(
    tmp_path: pathlib.Path,
) -> None:
    ctx = context.WorkContext(
        active_settings=None,
        patches_dir=tmp_path / "overrides/patches",
        sdists_repo=tmp_path / "sdists-repo",
        wheels_repo=tmp_path / "wheels-repo",
        work_dir=tmp_path / "work-dir",
        wheel_server_url="",
        cleanup=False,
    )
    ctx.setup()
    req = Requirement("mypkg==1.0")
    version = Version("1.0")

    existing = ctx.work_dir / "mypkg-1.0" / "mypkg-1.0"
    existing.mkdir(parents=True)
    (existing / "setup.py").write_text("# old")

    result, is_new = sources.unpack_source(
        ctx=ctx,
        req=req,
        version=version,
        source_filename=tmp_path / "mypkg-1.0.tar.gz",
    )

    assert is_new is False
    assert result == existing
    assert (result / "setup.py").read_text() == "# old"


@patch("fromager.overrides.find_and_invoke")
def test_download_source_regular_package(
    mock_invoke: Mock,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    expected = tmp_path / "pkg-1.0.tar.gz"
    expected.write_text("test")
    mock_invoke.return_value = expected
    req = Requirement("pkg==1.0")

    result = sources.download_source(
        ctx=tmp_context,
        req=req,
        version=Version("1.0"),
        download_url="https://pkg.test/pkg-1.0.tar.gz",
    )

    assert result == packagesettings.DownloadedSource(
        path=expected, kind=packagesettings.DownloadKind.sdist
    )
    mock_invoke.assert_called_once()


def test_download_source_uses_configured_source_resolver(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Dispatch configured source downloads with a minimal candidate."""
    expected = tmp_path / "pkg-1.0.tar.gz"
    source_resolver = packagesettings.PyPISDistResolver(provider="pypi-sdist")
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    download_url = "https://pkg.test/pkg-1.0.tar.gz"
    expected_result = packagesettings.DownloadedSource(
        path=expected, kind=packagesettings.DownloadKind.sdist
    )
    with (
        patch.object(
            packagesettings.PyPISDistResolver,
            "_download",
            return_value=expected_result,
        ) as mock_download,
        patch.object(
            packagesettings.PackageBuildInfo,
            "source_resolver",
            new_callable=PropertyMock,
            return_value=source_resolver,
        ),
        patch("fromager.sources.overrides.find_and_invoke") as mock_invoke,
    ):
        result = sources.download_source(
            ctx=tmp_context, req=req, version=version, download_url=download_url
        )

    assert result == expected_result
    mock_download.assert_called_once_with(
        tmp_context,
        req,
        version,
        download_url,
        packagesettings.DownloadKind.sdist,
    )
    mock_invoke.assert_not_called()


def test_download_source_passes_configured_result_through(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Pass the configured resolver result through without modification."""
    configured_result = packagesettings.DownloadedSource(
        path=tmp_path / "pkg-1.0.tar.gz",
        kind=packagesettings.DownloadKind.tarball,
    )
    source_resolver = Mock()
    source_resolver.download.return_value = configured_result

    with patch.object(
        packagesettings.PackageBuildInfo,
        "source_resolver",
        new_callable=PropertyMock,
        return_value=source_resolver,
    ):
        result = sources.download_source(
            ctx=tmp_context,
            req=Requirement("pkg==1.0"),
            version=Version("1.0"),
            download_url="https://pkg.test/pkg-1.0.tar.gz",
        )

    assert result is configured_result


def test_download_source_preserves_configured_hook_result(
    tmp_context: context.WorkContext,
) -> None:
    """Carry the explicit hook artifact kind through source dispatch."""
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    download_url = "git+https://git.test/pkg.git@v1.0"
    expected = packagesettings.DownloadedSource(
        path=tmp_context.work_dir,
        kind=packagesettings.DownloadKind.git_checkout,
    )

    def hook(
        ctx: context.WorkContext,
        req: Requirement,
        version: Version,
        download_url: str,
        sdists_downloads_dir: pathlib.Path,
    ) -> packagesettings.DownloadedSource:
        assert ctx is tmp_context
        assert req == Requirement("pkg==1.0")
        assert version == Version("1.0")
        assert download_url == "git+https://git.test/pkg.git@v1.0"
        assert sdists_downloads_dir == tmp_context.sdists_downloads
        return expected

    with (
        patch.object(
            packagesettings.PackageBuildInfo,
            "source_resolver",
            new_callable=PropertyMock,
            return_value=packagesettings.HookSDistResolver(
                provider="hook-sdist", build_sdist=packagesettings.BuildSDist.pep517
            ),
        ),
        patch("fromager.overrides.find_override_method", return_value=hook),
    ):
        result = sources.download_source(
            ctx=tmp_context, req=req, version=version, download_url=download_url
        )

    assert result is expected


@patch("fromager.overrides.find_and_invoke", return_value="not-a-path")
def test_download_source_invalid_return_raises(
    mock_invoke: Mock,
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")

    with pytest.raises(ValueError):
        sources.download_source(
            ctx=tmp_context,
            req=req,
            version=Version("1.0"),
            download_url="https://pkg.test/pkg-1.0.tar.gz",
        )


@patch("fromager.sources.write_build_meta")
@patch("fromager.overrides.find_and_invoke")
def test_prepare_source_plugin_returns_path(
    mock_invoke: Mock,
    mock_write_meta: Mock,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    source_dir = tmp_path / "pkg-1.0"
    source_dir.mkdir()
    mock_invoke.return_value = source_dir
    req = Requirement("pkg==1.0")

    result = sources.prepare_source(
        ctx=tmp_context,
        req=req,
        source_filename=tmp_path / "pkg-1.0.tar.gz",
        version=Version("1.0"),
    )

    assert result == source_dir


def test_prepare_source_keeps_override_with_configured_resolver(
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    downloaded = packagesettings.DownloadedSource(
        path=checkout, kind=packagesettings.DownloadKind.git_checkout
    )
    source_resolver = Mock()
    source_resolver.download.return_value = downloaded

    def prepare_override(
        ctx: context.WorkContext,
        req: Requirement,
        source_filename: pathlib.Path,
        version: Version,
    ) -> pathlib.Path:
        assert ctx is tmp_context
        assert req == Requirement("pkg==1.0")
        assert source_filename == checkout
        assert version == Version("1.0")
        return checkout

    with (
        patch.object(
            packagesettings.PackageBuildInfo,
            "source_resolver",
            new_callable=PropertyMock,
            return_value=source_resolver,
        ),
        patch(
            "fromager.overrides.find_override_method", return_value=prepare_override
        ) as find_override_method,
    ):
        result = sources.download_source(
            ctx=tmp_context,
            req=req,
            version=version,
            download_url="git+https://code.test/org/pkg.git@v1.0",
        )
        prepared = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=result.path,
            version=version,
            download_kind=result.kind,
        )

    assert result is downloaded
    assert prepared == checkout
    source_resolver.download.assert_called_once_with(
        tmp_context,
        req,
        version,
        "git+https://code.test/org/pkg.git@v1.0",
    )
    find_override_method.assert_called_once_with(req.name, "prepare_source")
    assert (checkout.parent / "build-meta.json").is_file()


def test_prepare_source_git_checkout_rejects_dirty_retry(
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)

    def add_prepared_file(**_: object) -> None:
        (checkout / "prepared.txt").write_text("patched")

    with patch(
        "fromager.sources.prepare_new_source", side_effect=add_prepared_file
    ) as prepare_new_source:
        result = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=checkout,
            version=version,
            download_kind=packagesettings.DownloadKind.git_checkout,
        )
        with pytest.raises(ValueError, match="has local changes"):
            sources.prepare_source(
                ctx=tmp_context,
                req=req,
                source_filename=checkout,
                version=version,
                download_kind=packagesettings.DownloadKind.git_checkout,
            )

    assert result == checkout
    assert (checkout / "prepared.txt").read_text() == "patched"
    prepare_new_source.assert_called_once_with(
        ctx=tmp_context, req=req, source_root_dir=checkout, version=version
    )
    assert sources.read_build_meta(checkout.parent) == {
        "req": "pkg==1.0",
        "source-filename": str(checkout),
        "version": "1.0",
    }


def test_prepare_source_git_checkout_rejects_ignored_files(
    tmp_context: context.WorkContext,
) -> None:
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)
    (checkout / ".gitignore").write_text("build/\n")
    subprocess.run(["git", "-C", str(checkout), "add", ".gitignore"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@pkg.test",
            "commit",
            "-m",
            "Ignore build outputs",
        ],
        check=True,
        capture_output=True,
    )
    (checkout / "build").mkdir()
    (checkout / "build" / "generated.txt").write_text("generated")

    with patch("fromager.sources.prepare_new_source") as prepare_new_source:
        with pytest.raises(ValueError, match="has local changes"):
            sources.prepare_source(
                ctx=tmp_context,
                req=Requirement("pkg==1.0"),
                source_filename=checkout,
                version=Version("1.0"),
                download_kind=packagesettings.DownloadKind.git_checkout,
            )

    prepare_new_source.assert_not_called()


@pytest.mark.parametrize("change_kind", ["tracked", "ignored"])
def test_prepare_source_git_checkout_rejects_nested_submodule_changes(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
    change_kind: str,
) -> None:
    def run_git(repo: pathlib.Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout

    leaf = tmp_path / "leaf"
    leaf.mkdir()
    run_git(leaf, "init")
    (leaf / "tracked.txt").write_text("original")
    (leaf / ".gitignore").write_text("build/\n")
    run_git(leaf, "add", ".")
    run_git(
        leaf,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@pkg.test",
        "commit",
        "-m",
        "Initial leaf",
    )

    middle = tmp_path / "middle"
    middle.mkdir()
    run_git(middle, "init")
    run_git(
        middle,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(leaf),
        "leaf",
    )
    run_git(middle, "config", "-f", ".gitmodules", "submodule.leaf.ignore", "all")
    run_git(middle, "add", ".")
    run_git(
        middle,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@pkg.test",
        "commit",
        "-m",
        "Initial middle",
    )

    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    run_git(checkout, "init")
    run_git(
        checkout,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(middle),
        "middle",
    )
    run_git(checkout, "config", "-f", ".gitmodules", "submodule.middle.ignore", "all")
    run_git(checkout, "add", ".")
    run_git(
        checkout,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@pkg.test",
        "commit",
        "-m",
        "Initial checkout",
    )
    run_git(
        checkout,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "--recursive",
    )

    nested_checkout = checkout / "middle" / "leaf"
    if change_kind == "tracked":
        (nested_checkout / "tracked.txt").write_text("changed")
    else:
        (nested_checkout / "build").mkdir()
        (nested_checkout / "build" / "generated.txt").write_text("generated")

    assert (
        run_git(
            checkout,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignored=matching",
        )
        == ""
    )
    with patch("fromager.sources.prepare_new_source") as prepare_new_source:
        with pytest.raises(ValueError, match="has local changes"):
            sources.prepare_source(
                ctx=tmp_context,
                req=Requirement("pkg==1.0"),
                source_filename=checkout,
                version=Version("1.0"),
                download_kind=packagesettings.DownloadKind.git_checkout,
            )

    prepare_new_source.assert_not_called()


def test_prepare_source_checkout_ignores_stale_build_metadata(
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)
    (checkout.parent / "build-meta.json").write_text("stale")

    with patch("fromager.sources.prepare_new_source") as prepare_new_source:
        result = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=checkout,
            version=version,
            download_kind=packagesettings.DownloadKind.git_checkout,
        )

    assert result == checkout
    prepare_new_source.assert_called_once()
    assert sources.read_build_meta(checkout.parent)["source-filename"] == str(checkout)


def test_prepare_source_git_checkout_runs_preparation_steps(
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)

    with (
        patch("fromager.sources.patch_source") as patch_source,
        patch(
            "fromager.sources.pyproject.apply_project_override"
        ) as apply_project_override,
        patch("fromager.sources.vendor_rust.vendor_rust") as vendor_rust,
    ):
        result = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=checkout,
            version=version,
            download_kind=packagesettings.DownloadKind.git_checkout,
        )

    assert result == checkout
    patch_source.assert_called_once_with(tmp_context, checkout, req, version)
    apply_project_override.assert_called_once_with(
        ctx=tmp_context, req=req, sdist_root_dir=checkout
    )
    vendor_rust.assert_called_once_with(
        req, tmp_context.package_build_info(req).build_dir(checkout)
    )


def test_prepare_source_rejects_non_git_directory(
    tmp_context: context.WorkContext,
) -> None:
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)

    with pytest.raises(ValueError, match="is not a Git checkout"):
        sources.prepare_source(
            ctx=tmp_context,
            req=Requirement("pkg==1.0"),
            source_filename=checkout,
            version=Version("1.0"),
            download_kind=packagesettings.DownloadKind.git_checkout,
        )


def test_prepare_source_git_kind_rejects_archive_file(
    tmp_context: context.WorkContext,
) -> None:
    archive = tmp_context.sdists_downloads / "pkg-1.0.tar.gz"
    archive.write_bytes(b"archive")

    with pytest.raises(ValueError, match="is not a Git checkout"):
        sources.prepare_source(
            ctx=tmp_context,
            req=Requirement("pkg==1.0"),
            source_filename=archive,
            version=Version("1.0"),
            download_kind=packagesettings.DownloadKind.git_checkout,
        )

    assert archive.read_bytes() == b"archive"


def test_prepare_source_path_only_rejects_checkout_without_removing_it(
    tmp_context: context.WorkContext,
) -> None:
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    (checkout / "keep.txt").write_text("original")

    with pytest.raises(ValueError, match="is a directory, not a source archive"):
        sources.prepare_source(
            ctx=tmp_context,
            req=Requirement("pkg==1.0"),
            source_filename=checkout,
            version=Version("1.0"),
        )

    assert (checkout / "keep.txt").read_text() == "original"


@pytest.mark.parametrize(
    "download_kind",
    [packagesettings.DownloadKind.sdist, packagesettings.DownloadKind.tarball],
)
def test_prepare_source_archive_still_unpacks_and_prepares(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
    download_kind: packagesettings.DownloadKind,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    content = tmp_path / "content" / "pkg-1.0"
    content.mkdir(parents=True)
    (content / "pyproject.toml").write_text("[build-system]\n")
    archive = tmp_path / "pkg-1.0.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(content, arcname="pkg-1.0")

    with patch("fromager.sources.prepare_new_source") as prepare_new_source:
        result = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=archive,
            version=version,
            download_kind=download_kind,
        )

    expected = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    assert result == expected
    assert (result / "pyproject.toml").is_file()
    prepare_new_source.assert_called_once_with(
        ctx=tmp_context, req=req, source_root_dir=expected, version=version
    )
    assert sources.read_build_meta(result.parent)["source-filename"] == str(archive)


def test_prepare_source_checkout_keeps_override_contract(
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)

    with patch(
        "fromager.sources.overrides.find_and_invoke", return_value=(checkout, True)
    ) as invoke:
        result = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=checkout,
            version=version,
            download_kind=packagesettings.DownloadKind.git_checkout,
        )

    assert result == checkout
    invoke.assert_called_once_with(
        req.name,
        "prepare_source",
        sources.default_prepare_git_checkout,
        ctx=tmp_context,
        req=req,
        source_filename=checkout,
        version=version,
    )
    assert (checkout.parent / "build-meta.json").is_file()


def test_prepare_source_git_override_calls_public_default(
    tmp_context: context.WorkContext,
) -> None:
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    checkout = tmp_context.work_dir / "pkg-1.0" / "pkg-1.0"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", str(checkout)], check=True, capture_output=True)

    def prepare_override(
        ctx: context.WorkContext,
        req: Requirement,
        source_filename: pathlib.Path,
        version: Version,
    ) -> tuple[pathlib.Path, bool]:
        assert ctx is tmp_context
        assert req == Requirement("pkg==1.0")
        assert source_filename == checkout
        assert version == Version("1.0")
        return sources.default_prepare_git_checkout(ctx, req, source_filename, version)

    with (
        patch("fromager.overrides.find_override_method", return_value=prepare_override),
        patch("fromager.sources.prepare_new_source") as prepare_new_source,
    ):
        result = sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=checkout,
            version=version,
            download_kind=packagesettings.DownloadKind.git_checkout,
        )

    assert result == checkout
    prepare_new_source.assert_called_once_with(
        ctx=tmp_context, req=req, source_root_dir=checkout, version=version
    )
    assert (checkout.parent / "build-meta.json").is_file()


def test_prepare_source_rejects_prebuilt_wheel_kind(
    tmp_context: context.WorkContext,
) -> None:
    with patch("fromager.sources.overrides.find_and_invoke") as invoke:
        with pytest.raises(ValueError, match="cannot prepare source"):
            sources.prepare_source(
                ctx=tmp_context,
                req=Requirement("pkg==1.0"),
                source_filename=tmp_context.wheels_prebuilt / "pkg-1.0.whl",
                version=Version("1.0"),
                download_kind=packagesettings.DownloadKind.prebuilt_wheel,
            )

    invoke.assert_not_called()


@patch("fromager.sources.write_build_meta")
@patch("fromager.overrides.find_and_invoke")
def test_prepare_source_plugin_returns_tuple(
    mock_invoke: Mock,
    mock_write_meta: Mock,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    source_dir = tmp_path / "pkg-1.0"
    source_dir.mkdir()
    mock_invoke.return_value = (source_dir, True)
    req = Requirement("pkg==1.0")

    result = sources.prepare_source(
        ctx=tmp_context,
        req=req,
        source_filename=tmp_path / "pkg-1.0.tar.gz",
        version=Version("1.0"),
    )

    assert result == source_dir


@patch("fromager.sources.write_build_meta")
@patch("fromager.overrides.find_and_invoke")
def test_prepare_source_plugin_returns_bad_tuple(
    mock_invoke: Mock,
    mock_write_meta: Mock,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    mock_invoke.return_value = (tmp_path, True, "bad")
    req = Requirement("pkg==1.0")

    with pytest.raises(ValueError):
        sources.prepare_source(
            ctx=tmp_context,
            req=req,
            source_filename=tmp_path / "pkg-1.0.tar.gz",
            version=Version("1.0"),
        )


@pytest.mark.parametrize(
    "source_resolver",
    [
        packagesettings.GitHubTagCloneResolver(
            provider="github-tag-git",
            project_url=pydantic.HttpUrl("https://github.test/org/pkg"),
        ),
        packagesettings.HookSDistResolver(
            provider="hook-sdist", build_sdist=packagesettings.BuildSDist.pep517
        ),
        packagesettings.PyPISDistResolver(
            provider="pypi-sdist", build_sdist=packagesettings.BuildSDist.pep517
        ),
        packagesettings.PyPIDownloadResolver(
            provider="pypi-download",
            download_url=pydantic.HttpUrl("https://pkg.test/pkg-{version}.tar.gz"),
            download_kind=packagesettings.DownloadKind.tarball,
            build_sdist=packagesettings.BuildSDist.pep517,
        ),
        packagesettings.VersionMapGitResolver(
            provider="versionmap-git",
            clone_url=pydantic.AnyUrl("https://git.test/pkg.git"),
            versionmap={"1.0": "refs/tags/v1.0"},
        ),
    ],
    ids=["git-clone", "hook-source", "pypi-sdist", "pypi-download", "versionmap-git"],
)
@pytest.mark.parametrize("has_override", [False, True])
def test_build_sdist_uses_pep517_for_configured_source(
    source_resolver: (
        packagesettings.GitHubTagCloneResolver
        | packagesettings.HookSDistResolver
        | packagesettings.PyPISDistResolver
        | packagesettings.PyPIDownloadResolver
        | packagesettings.VersionMapGitResolver
    ),
    has_override: bool,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Prefer PEP 517 and warn when it replaces an installed build hook."""
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    build_env = Mock()
    sdist_root_dir = tmp_path / "src"
    sdist_file = tmp_context.sdists_builds / "pkg-1.0.tar.gz"
    sdist_file.write_text("fake sdist")
    override = Mock() if has_override else None
    with (
        patch.object(
            packagesettings.PackageBuildInfo,
            "source_resolver",
            new_callable=PropertyMock,
            return_value=source_resolver,
        ),
        patch("fromager.packagesettings.get_extra_environ", return_value={}),
        patch("fromager.sources.pep517_build_sdist", return_value=sdist_file) as pep517,
        patch("fromager.sources.overrides.find_and_invoke") as find_and_invoke,
        patch(
            "fromager.sources.overrides.find_override_method", return_value=override
        ) as find_override,
    ):
        result = sources.build_sdist(
            ctx=tmp_context,
            req=req,
            version=version,
            sdist_root_dir=sdist_root_dir,
            build_env=build_env,
        )

    assert result == sdist_file.resolve()
    pep517.assert_called_once_with(
        ctx=tmp_context,
        extra_environ={},
        req=req,
        version=version,
        sdist_root_dir=sdist_root_dir,
        build_env=build_env,
    )
    find_and_invoke.assert_not_called()
    find_override.assert_called_once_with(req.name, "build_sdist")
    warning = (
        "ignoring build_sdist override because source.build_sdist is pep517; "
        "set source.build_sdist: hook to use it"
    )
    assert (warning in caplog.text) is has_override
    if override is not None:
        override.assert_not_called()


@pytest.mark.parametrize(
    ("source_config", "has_override", "uses_hook"),
    [
        pytest.param("", False, True, id="legacy"),
        pytest.param("", True, True, id="legacy-override"),
        pytest.param(
            "source:\n  provider: pypi-sdist\n", False, False, id="pypi-sdist"
        ),
        pytest.param(
            "source:\n  provider: pypi-sdist\n", True, False, id="pypi-sdist-override"
        ),
        pytest.param(
            "source:\n  provider: hook-sdist\n  build_sdist: tarball-build-dir\n",
            False,
            False,
            id="hook-sdist-build-dir",
        ),
        pytest.param(
            "source:\n  provider: hook-sdist\n  build_sdist: tarball-build-dir\n",
            True,
            False,
            id="hook-sdist-build-dir-override",
        ),
        pytest.param(
            "source:\n"
            "  provider: github-tag-git\n"
            "  project_url: https://github.test/org/pkg\n"
            "  build_sdist: tarball-build-dir\n",
            False,
            False,
            id="git-build-dir",
        ),
        pytest.param(
            "source:\n"
            "  provider: github-tag-git\n"
            "  project_url: https://github.test/org/pkg\n"
            "  build_sdist: tarball-build-dir\n",
            True,
            False,
            id="git-build-dir-override",
        ),
        pytest.param(
            "source:\n  provider: pypi-sdist\n  build_sdist: hook\n",
            True,
            True,
            id="pypi-sdist-hook",
        ),
        pytest.param(
            "source:\n"
            "  provider: pypi-download\n"
            "  download_url: https://pkg.test/pkg-{version}.tar.gz\n"
            "  download_kind: tarball\n"
            "  build_sdist: hook\n",
            True,
            True,
            id="pypi-download-hook",
        ),
        pytest.param(
            "source:\n  provider: hook-sdist\n  build_sdist: hook\n",
            True,
            True,
            id="hook-sdist-hook",
        ),
        pytest.param(
            "source:\n"
            "  provider: github-tag-git\n"
            "  project_url: https://github.test/org/pkg\n"
            "  build_sdist: hook\n",
            True,
            True,
            id="git-hook",
        ),
        pytest.param(
            "source:\n  provider: pypi-sdist\n"
            "variants:\n  cpu:\n    source:\n"
            "      provider: pypi-sdist\n      build_sdist: hook\n",
            True,
            True,
            id="variant-hook",
        ),
        pytest.param(
            "source:\n  provider: pypi-sdist\n  build_sdist: hook\n"
            "variants:\n  cpu:\n    source:\n      provider: pypi-sdist\n",
            True,
            False,
            id="variant-build-dir",
        ),
        pytest.param(
            "source:\n"
            "  provider: versionmap-git\n"
            "  clone_url: https://git.test/pkg.git\n"
            "  versionmap: {'1.0': 'refs/tags/v1.0'}\n"
            "  build_sdist: tarball\n",
            False,
            False,
            id="versionmap-git-tarball",
        ),
        pytest.param(
            "source:\n"
            "  provider: versionmap-git\n"
            "  clone_url: https://git.test/pkg.git\n"
            "  versionmap: {'1.0': 'refs/tags/v1.0'}\n"
            "  build_sdist: tarball\n",
            True,
            False,
            id="versionmap-git-tarball-override",
        ),
        pytest.param(
            "source:\n"
            "  provider: versionmap-git\n"
            "  clone_url: https://git.test/pkg.git\n"
            "  versionmap: {'1.0': 'refs/tags/v1.0'}\n"
            "  build_sdist: hook\n",
            True,
            True,
            id="versionmap-git-hook",
        ),
    ],
)
def test_build_sdist_uses_configured_strategy_or_legacy_hook(
    source_config: str,
    has_override: bool,
    uses_hook: bool,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Use configured strategies directly and keep hooks for legacy and hook settings."""
    # Arrange
    if source_config:
        ps = packagesettings.PackageSettings.from_string("pkg", source_config)
        tmp_context.settings._package_settings[ps.name] = ps
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    build_env = Mock()
    sdist_root_dir = tmp_path / "src"
    sdist_file = tmp_context.sdists_builds / "pkg-1.0.tar.gz"
    sdist_file.write_text("fake sdist")
    override = Mock() if has_override else None

    # Act
    with (
        patch(
            "fromager.overrides.find_override_method", return_value=override
        ) as find_override,
        patch(
            "fromager.sources.overrides.find_and_invoke", return_value=sdist_file
        ) as find_and_invoke,
        patch("fromager.sources.pep517_build_sdist") as pep517,
        patch(
            "fromager.sources.default_build_sdist", return_value=sdist_file
        ) as tarball,
        patch("fromager.packagesettings.get_extra_environ", return_value={}),
    ):
        result = sources.build_sdist(
            ctx=tmp_context,
            req=req,
            version=version,
            sdist_root_dir=sdist_root_dir,
            build_env=build_env,
        )

    # Assert
    assert result == sdist_file.resolve()
    build_kwargs = dict(
        ctx=tmp_context,
        extra_environ={},
        req=req,
        version=version,
        sdist_root_dir=sdist_root_dir,
        build_dir=sdist_root_dir,
        build_env=build_env,
    )
    if uses_hook:
        find_and_invoke.assert_called_once_with(
            req.name, "build_sdist", tarball, **build_kwargs
        )
        tarball.assert_not_called()
    else:
        find_and_invoke.assert_not_called()
        tarball.assert_called_once_with(**build_kwargs)
    pep517.assert_not_called()
    if source_config:
        # Either the hook requirement or the skipped-override warning looks
        # up the hook, but a configured strategy never invokes it.
        find_override.assert_called_once_with(req.name, "build_sdist")
        if override is not None and not uses_hook:
            override.assert_not_called()
    else:
        find_override.assert_not_called()
    warning = (
        "ignoring build_sdist override because source.build_sdist is tarball-build-dir"
    )
    assert (warning in caplog.text) is (not uses_hook and has_override)


@pytest.mark.parametrize(
    ("build_sdist", "sdist_base", "deprecated"),
    [
        pytest.param("tarball-build-dir", "build", False, id="build-dir"),
        pytest.param("tarball-root-dir", "root", False, id="root-dir"),
        pytest.param("tarball", "build", True, id="deprecated-tarball"),
    ],
)
def test_build_sdist_selects_tarball_base(
    build_sdist: str,
    sdist_base: str,
    deprecated: bool,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pack the configured directory and warn about the deprecated alias."""
    # Arrange
    ps = packagesettings.PackageSettings.from_string(
        "pkg",
        "build_dir: python\n"
        "source:\n"
        "  provider: pypi-sdist\n"
        f"  build_sdist: {build_sdist}\n",
    )
    tmp_context.settings._package_settings[ps.name] = ps
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    sdist_root_dir = tmp_path / "pkg-1.0"
    build_dir = sdist_root_dir / "python"
    build_dir.mkdir(parents=True)
    sdist_file = tmp_context.sdists_builds / "pkg-1.0.tar.gz"
    sdist_file.write_text("fake sdist")
    build_env = Mock()
    expected_kwargs: dict[str, object] = dict(
        ctx=tmp_context,
        extra_environ={},
        req=req,
        version=version,
        sdist_root_dir=sdist_root_dir,
        build_dir=build_dir,
        build_env=build_env,
    )
    if sdist_base == "root":
        expected_kwargs["sdist_base_dir"] = sdist_root_dir

    # Act
    with (
        patch(
            "fromager.sources.default_build_sdist", return_value=sdist_file
        ) as default,
        patch("fromager.packagesettings.get_extra_environ", return_value={}),
    ):
        result = sources.build_sdist(
            ctx=tmp_context,
            req=req,
            version=version,
            sdist_root_dir=sdist_root_dir,
            build_env=build_env,
        )

    # Assert
    assert result == sdist_file.resolve()
    default.assert_called_once_with(**expected_kwargs)
    deprecation = "source.build_sdist 'tarball' is deprecated"
    assert (deprecation in caplog.text) is deprecated


@pytest.mark.parametrize(
    "source_config",
    [
        pytest.param("", id="legacy"),
        pytest.param(
            "source:\n  provider: pypi-sdist\n  build_sdist: hook\n",
            id="pypi-sdist-hook",
        ),
    ],
)
def test_build_sdist_hook_can_archive_repository(
    source_config: str,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Selected hooks can archive the whole prepared repository."""
    # Arrange
    ps = packagesettings.PackageSettings.from_string(
        "pkg", "build_dir: python\n" + source_config
    )
    tmp_context.settings._package_settings[ps.name] = ps
    req = Requirement("pkg==1.0")
    version = Version("1.0")
    build_env = Mock(spec=build_environment.BuildEnvironment)
    sdist_root_dir = tmp_path / "pkg-1.0"
    build_dir = sdist_root_dir / "python"
    build_dir.mkdir(parents=True)
    (build_dir / "setup.py").write_text("# Wheel build also needs ../native.c.\n")
    (sdist_root_dir / "native.c").write_text("int value(void) { return 1; }\n")
    hook_calls: list[pathlib.Path] = []

    def archive_repository(
        ctx: context.WorkContext,
        extra_environ: dict[str, str],
        req: Requirement,
        version: Version,
        sdist_root_dir: pathlib.Path,
        build_env: build_environment.BuildEnvironment,
        build_dir: pathlib.Path,
    ) -> pathlib.Path:
        """Keep the whole repository while the wheel builds from a subdirectory."""
        hook_calls.append(build_dir)
        (sdist_root_dir / "generated.txt").write_text(extra_environ["BUILD_VALUE"])
        return sources.default_build_sdist(
            ctx=ctx,
            extra_environ=extra_environ,
            req=req,
            version=version,
            sdist_root_dir=sdist_root_dir,
            build_env=build_env,
            build_dir=sdist_root_dir,
        )

    # Act
    with (
        patch(
            "fromager.overrides.find_override_method", return_value=archive_repository
        ),
        patch(
            "fromager.packagesettings.get_extra_environ",
            return_value={"BUILD_VALUE": "prepared"},
        ),
    ):
        sdist_file = sources.build_sdist(
            ctx=tmp_context,
            req=req,
            version=version,
            sdist_root_dir=sdist_root_dir,
            build_env=build_env,
        )

    # Assert
    assert sdist_file == tmp_context.sdists_builds / "pkg-1.0.tar.gz"
    assert hook_calls == [build_dir]
    with tarfile.open(sdist_file, "r:gz") as sdist:
        names = sdist.getnames()
        generated = sdist.extractfile("pkg-1.0/generated.txt")
        assert generated is not None
        assert generated.read() == b"prepared"
    assert "pkg-1.0/PKG-INFO" in names
    assert "pkg-1.0/native.c" in names
    assert "pkg-1.0/generated.txt" in names
    assert "pkg-1.0/python/setup.py" in names


@pytest.mark.parametrize("hook", [None, "not-callable"])
def test_build_sdist_requires_selected_hook(
    hook: str | None,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Reject a missing selected hook before invoking environment or build hooks."""
    req = Requirement("pkg==1.0")
    ps = packagesettings.PackageSettings.from_string(
        "pkg", "source:\n  provider: pypi-sdist\n  build_sdist: hook\n"
    )
    tmp_context.settings._package_settings[ps.name] = ps
    with (
        patch("fromager.overrides.find_override_method", return_value=hook),
        patch("fromager.packagesettings.get_extra_environ") as extra_environ,
        patch("fromager.sources.pep517_build_sdist") as pep517,
        patch("fromager.sources.default_build_sdist") as tarball,
    ):
        with pytest.raises(
            ValueError,
            match=r"pkg: source\.build_sdist='hook' requires a callable build_sdist override hook",
        ):
            sources.build_sdist(
                ctx=tmp_context,
                req=req,
                version=Version("1.0"),
                sdist_root_dir=tmp_path,
                build_env=Mock(spec=build_environment.BuildEnvironment),
            )

    extra_environ.assert_not_called()
    pep517.assert_not_called()
    tarball.assert_not_called()


@pytest.mark.parametrize(
    "source_config",
    [
        pytest.param(
            "source:\n  provider: pypi-sdist\n  build_sdist: hook\n",
            id="package-hook",
        ),
        pytest.param(
            "variants:\n  cpu:\n    source:\n"
            "      provider: pypi-sdist\n      build_sdist: hook\n",
            id="variant-hook",
        ),
        pytest.param(
            "source:\n  provider: pypi-sdist\n  build_sdist: hook\n"
            "variants:\n  cpu:\n    env:\n      BUILD_VALUE: prepared\n",
            id="inherited-hook",
        ),
    ],
)
@pytest.mark.parametrize("hook", [None, "not-callable"])
def test_require_build_sdist_hook_rejects_unusable_hook(
    source_config: str, hook: str | None, tmp_context: context.WorkContext
) -> None:
    """Reject a missing or non-callable hook for the selected variant."""
    ps = packagesettings.PackageSettings.from_string("test-pkg", source_config)
    tmp_context.settings._package_settings[ps.name] = ps

    with patch("fromager.overrides.find_override_method", return_value=hook):
        with pytest.raises(
            ValueError,
            match=r"test-pkg: source\.build_sdist='hook' requires a callable",
        ):
            sources.require_build_sdist_hook(
                ctx=tmp_context, req=Requirement("test-pkg")
            )


@pytest.mark.parametrize(
    "source_config",
    [
        pytest.param("", id="legacy"),
        pytest.param("source:\n  provider: pypi-sdist\n", id="pypi-sdist"),
        pytest.param(
            "source:\n  provider: pypi-sdist\n  build_sdist: hook\n"
            "variants:\n  cpu:\n    source:\n      provider: pypi-sdist\n",
            id="variant-replaces-package-hook",
        ),
        pytest.param(
            "variants:\n  cuda:\n    source:\n"
            "      provider: pypi-sdist\n      build_sdist: hook\n",
            id="inactive-variant-hook",
        ),
    ],
)
def test_require_build_sdist_hook_skips_unselected_hook(
    source_config: str, tmp_context: context.WorkContext
) -> None:
    """Do not look up a hook unless the effective settings select it."""
    ps = packagesettings.PackageSettings.from_string("test-pkg", source_config)
    tmp_context.settings._package_settings[ps.name] = ps

    with patch("fromager.overrides.find_override_method") as find_override:
        sources.require_build_sdist_hook(ctx=tmp_context, req=Requirement("test-pkg"))

    find_override.assert_not_called()


@pytest.mark.parametrize(
    ("output", "error_type", "message"),
    [
        ("missing", FileNotFoundError, "pkg-1.0.tar.gz"),
        ("outside", ValueError, "is not in sdists build directory"),
        ("other-1.0.tar.gz", ValueError, "does not match requirement"),
        ("pkg-2.0.tar.gz", ValueError, "does not match public version"),
        ("exception", RuntimeError, "sdist generation failed"),
    ],
)
def test_build_sdist_validates_selected_hook_result(
    output: str,
    error_type: type[Exception],
    message: str,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Reject invalid hook output and propagate hook failures without fallback."""
    ps = packagesettings.PackageSettings.from_string(
        "pkg", "source:\n  provider: pypi-sdist\n  build_sdist: hook\n"
    )
    tmp_context.settings._package_settings[ps.name] = ps
    if output == "outside":
        sdist_file = tmp_path / "pkg-1.0.tar.gz"
    else:
        filename = "pkg-1.0.tar.gz" if output == "missing" else output
        sdist_file = tmp_context.sdists_builds / filename
    if output not in {"missing", "exception"}:
        sdist_file.touch()

    def hook(
        ctx: context.WorkContext,
        extra_environ: dict[str, str],
        req: Requirement,
        version: Version,
        sdist_root_dir: pathlib.Path,
        build_env: build_environment.BuildEnvironment,
        build_dir: pathlib.Path,
    ) -> pathlib.Path:
        """Return invalid output or raise a generation error."""
        if output == "exception":
            raise RuntimeError("sdist generation failed")
        return sdist_file

    with (
        patch("fromager.overrides.find_override_method", return_value=hook),
        patch("fromager.packagesettings.get_extra_environ", return_value={}),
        patch("fromager.sources.pep517_build_sdist") as pep517,
        patch("fromager.sources.default_build_sdist") as tarball,
    ):
        with pytest.raises(error_type, match=message):
            sources.build_sdist(
                ctx=tmp_context,
                req=Requirement("pkg==1.0"),
                version=Version("1.0"),
                sdist_root_dir=tmp_path,
                build_env=Mock(spec=build_environment.BuildEnvironment),
            )

    pep517.assert_not_called()
    tarball.assert_not_called()


@pytest.mark.parametrize("strategy", [None, "unsupported"])
def test_build_sdist_rejects_unsupported_configured_strategy(
    strategy: str | None,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Reject unsupported configured strategies without calling a builder or hook."""
    source_resolver = Mock(build_sdist=strategy)
    with (
        patch.object(
            packagesettings.PackageBuildInfo,
            "source_resolver",
            new_callable=PropertyMock,
            return_value=source_resolver,
        ),
        patch("fromager.packagesettings.get_extra_environ", return_value={}),
        patch("fromager.sources.overrides.find_override_method", return_value=None),
        patch("fromager.sources.overrides.find_and_invoke") as find_and_invoke,
        patch("fromager.sources.pep517_build_sdist") as pep517,
        patch("fromager.sources.default_build_sdist") as tarball,
    ):
        with pytest.raises(
            ValueError, match=r"unsupported source\.build_sdist strategy"
        ):
            sources.build_sdist(
                ctx=tmp_context,
                req=Requirement("pkg==1.0"),
                version=Version("1.0"),
                sdist_root_dir=tmp_path / "src",
                build_env=Mock(),
            )

    find_and_invoke.assert_not_called()
    pep517.assert_not_called()
    tarball.assert_not_called()


@patch("fromager.overrides.find_and_invoke")
@patch("fromager.packagesettings.get_extra_environ", return_value={})
def test_build_sdist_raises_file_not_found(
    mock_environ: Mock,
    mock_invoke: Mock,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    mock_invoke.return_value = tmp_context.sdists_builds / "nonexistent-1.0.tar.gz"

    req = Requirement("pkg==1.0")
    build_env = Mock()

    with pytest.raises(FileNotFoundError):
        sources.build_sdist(
            ctx=tmp_context,
            req=req,
            version=Version("1.0"),
            sdist_root_dir=tmp_path / "src",
            build_env=build_env,
        )


@patch("fromager.overrides.find_and_invoke")
@patch("fromager.packagesettings.get_extra_environ", return_value={})
def test_build_sdist_raises_wrong_directory(
    mock_environ: Mock,
    mock_invoke: Mock,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    wrong_dir = tmp_path / "wrong"
    wrong_dir.mkdir()
    sdist_file = wrong_dir / "pkg-1.0.tar.gz"
    sdist_file.write_text("fake sdist")
    mock_invoke.return_value = sdist_file

    req = Requirement("pkg==1.0")
    build_env = Mock()

    with pytest.raises(ValueError):
        sources.build_sdist(
            ctx=tmp_context,
            req=req,
            version=Version("1.0"),
            sdist_root_dir=tmp_path / "src",
            build_env=build_env,
        )


@pytest.mark.parametrize(
    "req_name,expected_filename_part",
    [
        ("colpali-engine", "colpali_engine"),  # dashes -> underscores
        ("Colpali-Engine", "colpali_engine"),  # case-insensitive + normalization
        ("Cython", "cython"),  # case-insensitive
        ("oslo.messaging", "oslo_messaging"),  # dots -> underscores
        ("ruamel-yaml", "ruamel_yaml"),  # dashes -> underscores
    ],
)
def test_default_build_sdist_normalizes_filename(
    req_name: str,
    expected_filename_part: str,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Test that default_build_sdist creates normalized PEP 625 filenames."""
    req = Requirement(f"{req_name}==1.0.0")
    version = Version("1.0.0")
    sdist_root_dir = tmp_path / "src"
    sdist_root_dir.mkdir(parents=True)

    build_env = Mock()

    with patch("fromager.packagesettings.get_extra_environ", return_value={}):
        with patch("fromager.sources.ensure_pkg_info"):
            with patch("fromager.sources.tarballs.tar_reproducible"):
                # Call default_build_sdist
                sdist_file = sources.default_build_sdist(
                    ctx=tmp_context,
                    extra_environ={},
                    req=req,
                    version=version,
                    sdist_root_dir=sdist_root_dir,
                    build_env=build_env,
                    build_dir=sdist_root_dir,
                )

                # Verify the filename is normalized according to PEP 625
                expected_filename = f"{expected_filename_part}-1.0.0.tar.gz"
                assert sdist_file.name == expected_filename
                assert sdist_file.parent == tmp_context.sdists_builds


def test_default_build_sdist_normalizes_name_and_root(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Verify the sdist filename and archive root for a monorepo package."""
    sdist_root = tmp_path / "Foo.Bar-1.0"
    build_dir = sdist_root / "src"
    build_dir.mkdir(parents=True)
    (build_dir / "setup.py").write_text("from setuptools import setup; setup()\n")
    (build_dir / "module.py").write_text("# module\n")

    req = Requirement("Foo.Bar==1.0")
    version = Version("1.0")
    build_env = Mock()

    sdist_file = sources.default_build_sdist(
        ctx=tmp_context,
        extra_environ={},
        req=req,
        version=version,
        sdist_root_dir=sdist_root,
        build_env=build_env,
        build_dir=build_dir,
    )

    assert sdist_file.name == "foo_bar-1.0.tar.gz"
    assert sdist_file.parent == tmp_context.sdists_builds

    with tarfile.open(sdist_file, "r:gz") as tar:
        names = tar.getnames()
        top_levels = {name.split("/")[0] for name in names}
        assert top_levels == {"foo_bar-1.0"}
        assert "foo_bar-1.0/setup.py" in names


def test_default_build_sdist_root_dir_packs_full_tree(
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Pack the source root while adding PKG-INFO to the wheel build directory."""
    sdist_root = tmp_path / "Foo.Bar-1.0"
    build_dir = sdist_root / "python"
    build_dir.mkdir(parents=True)
    (build_dir / "setup.py").write_text("from setuptools import setup; setup()\n")
    (sdist_root / "native.c").write_text("int value(void) { return 1; }\n")

    sdist_file = sources.default_build_sdist(
        ctx=tmp_context,
        extra_environ={},
        req=Requirement("Foo.Bar==1.0"),
        version=Version("1.0"),
        sdist_root_dir=sdist_root,
        build_env=Mock(),
        build_dir=build_dir,
        sdist_base_dir=sdist_root,
    )

    with tarfile.open(sdist_file, "r:gz") as tar:
        names = tar.getnames()
    assert "foo_bar-1.0/native.c" in names
    assert "foo_bar-1.0/python/setup.py" in names
    assert "foo_bar-1.0/PKG-INFO" in names
    assert "foo_bar-1.0/python/PKG-INFO" in names


@pytest.mark.parametrize(
    "source_config",
    [
        pytest.param("", id="legacy"),
        pytest.param("source:\n  provider: pypi-sdist\n", id="package-source"),
        pytest.param(
            "variants:\n  cpu:\n    source:\n"
            "      provider: github-tag-git\n"
            "      project_url: https://github.test/org/pkg\n",
            id="variant-source",
        ),
    ],
)
@pytest.mark.parametrize("exclude_vcs", [None, False, True])
def test_default_build_sdist_exclude_vcs(
    source_config: str,
    exclude_vcs: bool | None,
    tmp_context: context.WorkContext,
    tmp_path: pathlib.Path,
) -> None:
    """Use the source profile's VCS policy unless explicitly overridden."""
    ps = packagesettings.PackageSettings.from_string("pkg", source_config)
    tmp_context.settings._package_settings[ps.name] = ps
    build_dir = tmp_path / "pkg-1.0"
    (build_dir / ".git" / "objects").mkdir(parents=True)
    (build_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (build_dir / "sub").mkdir()
    (build_dir / "sub" / ".git").write_text("gitdir: ../.git/modules/sub\n")
    (build_dir / "setup.py").write_text("from setuptools import setup; setup()\n")

    sdist_file = sources.default_build_sdist(
        ctx=tmp_context,
        extra_environ={},
        req=Requirement("pkg==1.0"),
        version=Version("1.0"),
        sdist_root_dir=build_dir,
        build_env=Mock(),
        build_dir=build_dir,
        exclude_vcs=exclude_vcs,
    )

    with tarfile.open(sdist_file, "r:gz") as tar:
        names = tar.getnames()
    assert "pkg-1.0/setup.py" in names
    has_vcs = {"pkg-1.0/.git/HEAD", "pkg-1.0/sub/.git"} <= set(names)
    should_exclude = bool(source_config) if exclude_vcs is None else exclude_vcs
    assert has_vcs is not should_exclude
    if should_exclude:
        assert not any(".git" in pathlib.PurePosixPath(name).parts for name in names)
