import logging
import pathlib
from unittest import mock

import pytest
import requests_mock
from click.testing import CliRunner

from fromager.__main__ import main as fromager
from fromager.commands import commands


def test_migrate_config(
    testdata_path: pathlib.Path, tmp_path: pathlib.Path, cli_runner: CliRunner
) -> None:
    config027 = testdata_path / "config-0.27"
    expected = config027 / "expected"
    output = tmp_path / "output"

    result = cli_runner.invoke(
        fromager,
        [
            "migrate-config",
            "--settings-file",
            str(config027 / "settings.yaml"),
            "--envs-dir",
            str(config027 / "envs"),
            "--output-dir",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.stdout

    expected_files = sorted(f.name for f in expected.iterdir())
    assert expected_files == sorted(f.name for f in output.iterdir())

    for filename in expected_files:
        expected_txt = expected.joinpath(filename).read_text()
        output_txt = output.joinpath(filename).read_text()
        assert output_txt == expected_txt


def test_fromager_version(cli_runner: CliRunner) -> None:
    result = cli_runner.invoke(fromager, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.startswith("fromager, version")


def test_output_dir_hidden_options(cli_runner: CliRunner) -> None:
    """--output-dir is visible in help; old per-directory flags are hidden."""
    result = cli_runner.invoke(fromager, ["--help"])
    assert "-O, --output-dir" in result.output
    lines = result.output.splitlines()
    option_lines = [line.strip() for line in lines if line.strip().startswith("-")]
    option_names = " ".join(option_lines)
    assert "--sdists-repo" not in option_names
    assert "--wheels-repo" not in option_names
    assert "--work-dir" not in option_names


def test_output_dir_sets_subdirectories(
    tmp_path: pathlib.Path, cli_runner: CliRunner
) -> None:
    """Passing -O <dir> creates sdists-repo, wheels-repo, work-dir under it."""
    out = tmp_path / "my-output"
    out.mkdir()

    result = cli_runner.invoke(
        fromager,
        ["-O", str(out), "canonicalize", "some-package"],
    )
    assert result.exit_code == 0, result.output
    assert (out / "sdists-repo").is_dir()
    assert (out / "wheels-repo").is_dir()
    assert (out / "work-dir").is_dir()


def test_output_dir_overridden_by_explicit_flags(
    tmp_path: pathlib.Path, cli_runner: CliRunner
) -> None:
    """Explicit --sdists-repo takes precedence over --output-dir."""
    out = tmp_path / "base"
    out.mkdir()

    result = cli_runner.invoke(
        fromager,
        [
            "-O",
            str(out),
            "--sdists-repo",
            str(tmp_path / "custom-sdists"),
            "canonicalize",
            "some-package",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "custom-sdists").is_dir()
    assert (out / "wheels-repo").is_dir()
    assert (out / "work-dir").is_dir()
    assert not (out / "sdists-repo").exists()


def test_multiple_constraints_files(
    tmp_path: pathlib.Path, cli_runner: CliRunner
) -> None:
    constraints1 = tmp_path / "constraints1.txt"
    constraints1.write_text("foo==1.0\nbar!=2.1.1\n")
    constraints2 = tmp_path / "constraints2.txt"
    constraints2.write_text("bar>=2.0\n")

    url = "https://fromager.test/remote-constraints.txt"

    with requests_mock.Mocker() as r:
        r.get(
            url,
            text="remote>=1.0\n",
        )
        result = cli_runner.invoke(
            fromager,
            [
                "--verbose",
                "-c",
                str(constraints1),
                "--constraints-file",
                str(constraints2),
                "--constraints-file",
                url,
                "lint",
            ],
        )
    assert result.exit_code == 0, result.output
    assert "foo==1.0" in result.output
    assert "bar!=2.1.1,>=2.0" in result.output
    assert "remote>=1.0" in result.output


KNOWN_COMMANDS: set[str] = {
    "bootstrap",
    "bootstrap-parallel",
    "build",
    "build-order",
    "build-parallel",
    "build-sequence",
    "canonicalize",
    "download-sequence",
    "find-updates",
    "graph",
    "lint",
    "lint-requirements",
    "list-overrides",
    "list-versions",
    "migrate-config",
    "minimize",
    "package",
    "stats",
    "step",
    "wheel-server",
}


def test_registered_eps() -> None:
    registered = {c.name for c in commands}
    assert registered == KNOWN_COMMANDS


@mock.patch(
    "fromager.external_commands.detect_network_isolation",
    side_effect=ValueError("unshare: failed"),
)
@mock.patch("fromager.commands.bootstrap.bootstrap.callback")
def test_network_isolation_unavailable_fails(
    m_bootstrap: mock.Mock,
    m_detect: mock.Mock,
    tmp_path: pathlib.Path,
    cli_runner: CliRunner,
) -> None:
    result = cli_runner.invoke(
        fromager,
        ["-O", str(tmp_path), "--network-isolation", "bootstrap", "pkg"],
    )
    assert result.exit_code == 2
    assert "network isolation is not available: unshare: failed" in result.output
    assert "--no-network-isolation" in result.output


@mock.patch("fromager.external_commands.detect_network_isolation")
@mock.patch("fromager.commands.bootstrap.bootstrap.callback")
def test_no_network_isolation_skips_check(
    m_bootstrap: mock.Mock,
    m_detect: mock.Mock,
    tmp_path: pathlib.Path,
    cli_runner: CliRunner,
) -> None:
    result = cli_runner.invoke(
        fromager,
        ["-O", str(tmp_path), "--no-network-isolation", "bootstrap", "pkg"],
    )
    assert result.exit_code == 0, result.output
    m_detect.assert_not_called()


@mock.patch(
    "fromager.external_commands.detect_network_isolation",
    side_effect=ValueError("unshare: failed"),
)
def test_non_build_command_skips_isolation_check(
    m_detect: mock.Mock, tmp_path: pathlib.Path, cli_runner: CliRunner
) -> None:
    """Commands that do not build work on hosts without network isolation."""
    result = cli_runner.invoke(
        fromager,
        ["-O", str(tmp_path), "canonicalize", "pkg"],
    )
    assert result.exit_code == 0, result.output
    m_detect.assert_not_called()


@mock.patch(
    "fromager.external_commands.detect_network_isolation",
    side_effect=ValueError("unshare: failed"),
)
def test_build_command_help_works_without_isolation(
    m_detect: mock.Mock,
    cli_runner: CliRunner,
) -> None:
    """--help must work even when network isolation is not available."""
    result = cli_runner.invoke(fromager, ["bootstrap", "--help"])
    assert result.exit_code == 0, result.output
    m_detect.assert_not_called()


@pytest.mark.parametrize(
    "args,level",
    [
        ([], logging.WARNING),
        (["--no-network-isolation"], logging.INFO),
    ],
)
@mock.patch("fromager.commands.bootstrap.bootstrap.callback")
def test_network_isolation_unsupported_platform_log(
    m_bootstrap: mock.Mock,
    tmp_path: pathlib.Path,
    cli_runner: CliRunner,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    level: int,
) -> None:
    """Warn only when isolation is off by default, not when opted out."""
    option = next(p for p in fromager.params if p.name == "network_isolation")
    monkeypatch.setattr(option, "default", False)
    with caplog.at_level(logging.INFO, logger="fromager.clickext"):
        result = cli_runner.invoke(fromager, ["-O", str(tmp_path), *args, "bootstrap"])
    assert result.exit_code == 0, result.output
    records = [
        r for r in caplog.records if r.getMessage().startswith("network isolation")
    ]
    assert len(records) == 1
    assert records[0].levelno == level


@pytest.mark.parametrize(
    "args,level",
    [
        ([], logging.WARNING),
        (["--no-network-isolation"], logging.INFO),
    ],
)
@mock.patch("fromager.commands.step.build_wheel.callback")
def test_step_build_command_isolation_log(
    m_build_wheel: mock.Mock,
    tmp_path: pathlib.Path,
    cli_runner: CliRunner,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    level: int,
) -> None:
    """The isolation log also covers build commands nested in a group."""
    option = next(p for p in fromager.params if p.name == "network_isolation")
    monkeypatch.setattr(option, "default", False)
    with caplog.at_level(logging.INFO, logger="fromager.clickext"):
        result = cli_runner.invoke(
            fromager, ["-O", str(tmp_path), *args, "step", "build-wheel", "pkg", "1.0"]
        )
    assert result.exit_code == 0, result.output
    records = [
        r for r in caplog.records if r.getMessage().startswith("network isolation")
    ]
    assert len(records) == 1
    assert records[0].levelno == level
