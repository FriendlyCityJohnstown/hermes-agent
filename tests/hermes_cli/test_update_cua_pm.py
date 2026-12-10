"""Updates reconcile owned CUA pins without bypassing native host setup."""

from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import escape

import pytest

import pm
from pm import defaults as pm_defaults
from pm import install as pm_install
from hermes_cli import tools_config_cua as setup
from hermes_cli import update_cmd_maint as update


@pytest.fixture
def refresh(monkeypatch):
    monkeypatch.setattr(update, "_load_updates_cfg", lambda: {"refresh_cua_driver": True})
    monkeypatch.delenv("HERMES_CUA_DRIVER_CMD", raising=False)
    monkeypatch.setenv("PATH", "")
    installed = Mock(return_value=SimpleNamespace())
    ensure = Mock()
    monkeypatch.setattr(pm, "installed_package", installed)
    monkeypatch.setattr(pm, "ensure", ensure)
    return installed, ensure


@pytest.mark.parametrize("disabled,installed,override", [
    (True, True, ""),
    (False, False, ""),
    (False, True, "custom-cua"),
])
def test_cua_refresh_skips_disabled_missing_or_external_driver(
    refresh, monkeypatch, disabled, installed, override,
):
    lookup, ensure = refresh
    monkeypatch.setattr(update, "_load_updates_cfg", lambda: {"refresh_cua_driver": not disabled})
    monkeypatch.setenv("HERMES_CUA_DRIVER_CMD", override)
    lookup.return_value = SimpleNamespace() if installed else None
    host_setup = Mock(side_effect=AssertionError("unexpected host setup"))
    monkeypatch.setattr(setup, "install_cua_driver", host_setup)

    update._refresh_cua_driver_after_update()

    ensure.assert_not_called()
    host_setup.assert_not_called()


@pytest.mark.platforms("linux")
def test_linux_refresh_reconciles_installed_pin(refresh):
    lookup, ensure = refresh
    update._refresh_cua_driver_after_update()
    lookup.assert_called_once_with("cua-driver", allow_outdated=True)
    ensure.assert_called_once_with("cua-driver", explicit=True)


@pytest.mark.platforms("windows")
@pytest.mark.parametrize("pin_current,autostart,task,install,notice", [
    pytest.param(True, False, None, False, False, id="current-on-demand"),
    pytest.param(False, False, None, True, False, id="outdated-on-demand"),
    pytest.param(True, True, "current", False, False, id="current-matching-task"),
    pytest.param(True, True, "stale", False, True, id="current-stale-task"),
    pytest.param(True, True, "disabled", False, True, id="current-disabled-task"),
    pytest.param(True, True, None, False, True, id="current-missing-task"),
    pytest.param(False, True, "stale", False, True, id="outdated-autostart"),
])
def test_windows_refresh_defers_only_when_autostart_needs_setup(
    refresh, monkeypatch, capsys, tmp_path, pin_current, autostart, task, install, notice,
):
    lookup, ensure = refresh
    current = SimpleNamespace(binary=tmp_path / "current" / "cua-driver.exe")
    old = SimpleNamespace(binary=tmp_path / "old" / "cua-driver.exe")

    def installed_package(name, *, allow_outdated=False):
        assert name == "cua-driver"
        if pin_current:
            return current
        return old if allow_outdated else None

    def query_task(command, **kwargs):
        assert autostart, "on-demand mode should not query the scheduled task"
        assert command == ["schtasks.exe", "/Query", "/TN", "cua-driver-serve", "/XML"]
        if task is None:
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
        binary = old.binary if task == "stale" else current.binary
        enabled = "false" if task == "disabled" else "true"
        xml = ('<?xml version="1.0" encoding="UTF-16"?>'
               '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
               f'<Settings><Enabled>{enabled}</Enabled></Settings>'
               f'<Actions><Exec><Command>{escape(str(binary))}</Command></Exec></Actions></Task>')
        return SimpleNamespace(returncode=0, stdout=xml.encode("utf-16"), stderr=b"")

    lookup.side_effect = installed_package
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"computer_use": {"autostart": autostart}})
    monkeypatch.setattr(setup.subprocess, "run", query_task)
    host_setup = Mock(side_effect=AssertionError("unattended UAC"))
    monkeypatch.setattr(setup, "install_cua_driver", host_setup)

    update._refresh_cua_driver_after_update()

    host_setup.assert_not_called()
    if install:
        ensure.assert_called_once_with("cua-driver", explicit=True)
    else:
        ensure.assert_not_called()
    output = capsys.readouterr().out
    assert ("UAC" in output) is notice
    assert ("hermes computer-use install --upgrade" in output) is notice


@pytest.mark.platforms("windows")
@pytest.mark.parametrize("already_installed", [False, True])
def test_windows_default_tools_respect_interactive_cua_refresh(
    refresh, monkeypatch, tmp_path, already_installed,
):
    lookup, ensure = refresh
    old = SimpleNamespace(binary=tmp_path / "old" / "cua-driver.exe")
    lookup.side_effect = lambda name, *, allow_outdated=False: (
        old if already_installed and allow_outdated and name == "cua-driver" else None
    )
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"computer_use": {"autostart": True}})
    monkeypatch.setattr(pm_install, "sealed", lambda: False)
    monkeypatch.setattr(pm_install, "lazy_installs_allowed", lambda: True)
    monkeypatch.setattr(pm_defaults, "default_packages", lambda names: ["cua-driver", "chromium"])

    update._install_default_tools_after_update()

    expected_tools = ["chromium"] if already_installed else ["cua-driver", "chromium"]
    assert [call.args[0] for call in ensure.call_args_list] == expected_tools


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("registration_exit", [0, 1])
def test_macos_refresh_registers_post_ensure_signed_app(
    refresh, monkeypatch, tmp_path, capsys, registration_exit,
):
    """Exercise native setup dispatch; no real LaunchServices or codesign writes."""
    from tools.computer_use import cua_backend_daemon as daemon

    lookup, ensure = refresh
    old = tmp_path / "old-cua-driver"
    app = tmp_path / "new-pin" / "CuaDriver.app"
    binary = app / "Contents" / "MacOS" / "cua-driver"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    lookup.return_value = SimpleNamespace(binary=old)

    def select_new(*args, **kwargs):
        lookup.return_value = SimpleNamespace(binary=binary)

    ensure.side_effect = select_new
    contract = Mock(return_value={"ready": True})
    monkeypatch.setattr(setup, "_cua_driver_contract_status", contract)
    validate = Mock()
    monkeypatch.setattr(daemon, "_validate_cua_driver_app_signature", validate)
    register = Mock(return_value=SimpleNamespace(returncode=registration_exit, stdout="", stderr=""))
    monkeypatch.setattr(setup, "_run_text", register)

    update._refresh_cua_driver_after_update()

    ensure.assert_called_once_with("cua-driver", explicit=True)
    contract.assert_called_once_with(str(binary))
    validate.assert_called_once_with(str(app))
    assert register.call_args.args[0][-2:] == ["-f", str(app)]
    assert ("app registration failed" in capsys.readouterr().out) == bool(registration_exit)
