"""Tests for the authority-profile gate on plugin installs.

Wires ``authority.allows('plugin_install')`` into ``hermes_cli.plugins_cmd``
as a second gate that composes with the existing ``should_allow_plugin_install``
scan verdict. The two layers answer distinct questions:

* ``should_allow_plugin_install`` -- "is this plugin tree safe to install?"
* ``authority.allows('plugin_install')`` -- "is the active profile allowed
  to install plugins at all?"

Both must pass. Scan-fail OR profile-deny refuses the install. The profile
gate fires before the scan so a denied install does not pay the scan cost.

Every gate decision (allow + deny) writes an audit log entry so the trail
is complete on both profiles; the deny-path audit is what makes
"I did not actually install this plugin" answerable under principal -- a
misuse that lands under production still leaves a trail.

Note on the audit format: this branch uses the upstream TSV format
(``"ts\\tprofile=<p>\\taction=<a>\\ttarget=<t>\\n"``). The P3 #8 fix
upgraded ``log_action`` to JSONL + credential redaction on the
``fix/pr-109588-p3-review-items`` branch; we deliberately do NOT change
the upstream audit format here, since that's a separate cross-cutting
refactor (#8) and this PR is scoped to gate wiring only.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import authority
from hermes_cli.plugins_cmd import (
    PluginOperationError,
    _authority_plugin_install_gate,
)


# ─── gate helper, unit-level ──────────────────────────────────────────────


class TestAuthorityPluginInstallGate:
    """The gate helper is the contract surface; everything below composes it."""

    def test_production_profile_denies_plugin_install(self, monkeypatch, tmp_path):
        """Production profile (default) refuses plugin installs with an
        error string that names the action AND tells the operator how to
        enable principal mode."""
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        (tmp_path / "config.yaml").write_text(
            "authority_profile: production\n", encoding="utf-8"
        )
        authority.reset_cache()

        err = _authority_plugin_install_gate("test-plugin")
        assert err is not None
        assert "plugin_install" in err
        assert "principal" in err
        assert "Refusing" in err

    def test_principal_profile_allows_plugin_install(self, monkeypatch, tmp_path):
        """Principal profile allows plugin installs and writes an audit
        entry. Returns ``None`` (not a truthy error string)."""
        monkeypatch.setattr(authority, "HERMES_HOME", tmp_path)
        (tmp_path / "config.yaml").write_text(
            "authority_profile: principal\n", encoding="utf-8"
        )
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        authority.reset_cache()

        err = _authority_plugin_install_gate("test-plugin")
        assert err is None

        # Audit log entry written.
        log_files = list((tmp_path / "cache" / "authority-actions").glob("*.log"))
        assert len(log_files) == 1
        content = log_files[0].read_text(encoding="utf-8")
        assert "plugin_install" in content
        assert "test-plugin" in content
        assert "profile=principal" in content

    def test_production_profile_still_logs_denial(self, monkeypatch, tmp_path):
        """A production-mode refusal ALSO writes an audit log entry so the
        trail records that someone tried to install this plugin. The
        operator can answer "did this plugin get installed?" from the log
        even when the gate refused."""
        monkeypatch.setattr(authority, "HERMES_HOME", tmp_path)
        (tmp_path / "config.yaml").write_text(
            "authority_profile: production\n", encoding="utf-8"
        )
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        authority.reset_cache()

        err = _authority_plugin_install_gate("sneaky-plugin")
        assert err is not None  # refused

        log_files = list((tmp_path / "cache" / "authority-actions").glob("*.log"))
        assert len(log_files) == 1
        content = log_files[0].read_text(encoding="utf-8")
        # The trail is what makes a denial recoverable; the entry is the
        # proof an attempt was made under production.
        assert "plugin_install" in content
        assert "sneaky-plugin" in content
        assert "profile=production" in content

    def test_authority_module_unavailable_fails_closed(self, monkeypatch):
        """When ``hermes_cli.authority`` cannot be imported the install is
        refused (production-style), since the whole point of the profile
        system is that "unknown state" cannot be used to bypass it.

        Mirrors the contract on ``file_tools_write_guards._check_sensitive_path``
        and ``skill_manager_tool._authority_skill_gate``.
        """
        # Force the gate's `from hermes_cli import authority` to fail.
        # The gate is the import site; we can't monkeypatch the gate's
        # local lookup, so we patch the plugins_cmd module's already-bound
        # ``authority`` symbol to be ``None`` and patch the import machinery
        # to raise on a re-attempt. Easier: re-import the gate from a
        # module where hermes_cli.authority is unreachable.
        #
        # The cleanest hermetic technique: inject a fake ``hermes_cli``
        # module whose ``authority`` attribute raises ImportError on access.
        import sys
        import types
        import hermes_cli

        class _AuthorityMissing:
            """Accessing this attribute raises ImportError."""
            def __getattr__(self, name):
                raise ImportError(f"simulated: hermes_cli.authority.{name} unreachable")

        # Save + replace hermes_cli.authority; the gate's
        # `from hermes_cli import authority` will bind to this sentinel,
        # then ``authority.allows(...)`` triggers the ImportError.
        original = hermes_cli.authority
        hermes_cli.authority = _AuthorityMissing()
        try:
            from hermes_cli.plugins_cmd import _authority_plugin_install_gate as gate
            err = gate("any-plugin")
        finally:
            hermes_cli.authority = original

        assert err is not None
        # The exact failure-mode message varies (ImportError path vs.
        # AttributeError path) but always advertises how to enable
        # principal mode and that the gate refused.
        assert "Refusing plugin install" in err
        assert "principal" in err

    def test_authority_allows_raising_fails_closed(self, monkeypatch, tmp_path):
        """When ``authority.allows()`` raises (corrupt state, transient
        error) the gate refuses the install. ``ble001`` is intentionally
        broad on the gate's exception catch."""
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        (tmp_path / "config.yaml").write_text(
            "authority_profile: principal\n", encoding="utf-8"
        )
        authority.reset_cache()

        def boom(_action):
            raise RuntimeError("authority backend exploded")

        monkeypatch.setattr(authority, "allows", boom)

        err = _authority_plugin_install_gate("any-plugin")
        assert err is not None
        assert "denied" in err.lower()

    def test_log_action_failure_does_not_block_gate(self, monkeypatch, tmp_path):
        """``log_action`` is best-effort; a filesystem failure there does
        not block the gate. The deny still denies; the allow still allows."""
        monkeypatch.setattr(authority, "HERMES_HOME", tmp_path)
        (tmp_path / "config.yaml").write_text(
            "authority_profile: principal\n", encoding="utf-8"
        )
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        authority.reset_cache()

        def boom(_action, _target=None):
            raise OSError("disk full")

        monkeypatch.setattr(authority, "log_action", boom)

        # Principal allow + broken log → still allowed.
        err = _authority_plugin_install_gate("any-plugin")
        assert err is None

        # Production + broken log → still denied; the gate does not propagate
        # the log failure, only the deny message.
        (tmp_path / "config.yaml").write_text(
            "authority_profile: production\n", encoding="utf-8"
        )
        authority.reset_cache()
        err = _authority_plugin_install_gate("any-plugin")
        assert err is not None
        assert "denied" in err.lower()


# ─── composition: gate + scan ─────────────────────────────────────────────


class TestGateComposesWithScan:
    """Both gates must pass. The spec contract is ``scan-fail OR profile-deny
    → refuse`` -- the gate helper is the profile layer; should_allow_plugin_install
    is the scan layer. Each is exercised independently here; their composition
    is verified by the integration tests below."""

    def test_gate_runs_only_once_per_decision(self, monkeypatch, tmp_path):
        """Profile-deny is the cheaper refusal: the gate calls
        ``authority.allows`` exactly once and returns; subsequent code
        paths see the gate's verdict via the caller's raise."""
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        (tmp_path / "config.yaml").write_text(
            "authority_profile: production\n", encoding="utf-8"
        )
        authority.reset_cache()

        call_count = []
        real_allows = authority.allows

        def counting_allows(action):
            call_count.append(action)
            return real_allows(action)

        monkeypatch.setattr(authority, "allows", counting_allows)

        err = _authority_plugin_install_gate("any-plugin")
        assert err is not None
        assert call_count == ["plugin_install"]


# ─── integration: gate is called from _install_plugin_core ───────────────


class TestGateIsWiredIntoInstallCore:
    """Verify the gate is actually invoked from the install code path,
    not just defined. Mocking the heavy bits (clone, scan) keeps the test
    fast and hermetic."""

    def test_install_core_raises_under_production_with_mock_clone(
        self, monkeypatch, tmp_path
    ):
        """A production-mode ``_install_plugin_core`` raises
        PluginOperationError containing the gate's denial string BEFORE
        the scan runs. Verified by patching the scan to raise on call --
        if the gate fires first, the scan never runs."""
        # Set up profile + plugins dir.
        monkeypatch.setattr(authority, "HERMES_HOME", tmp_path)
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        (tmp_path / "config.yaml").write_text(
            "authority_profile: production\n", encoding="utf-8"
        )
        authority.reset_cache()

        from hermes_cli import plugins_cmd
        monkeypatch.setattr(plugins_cmd, "get_hermes_home", lambda: tmp_path)

        # Build a fake plugin tree (manifest + marker).
        fake_tree = tmp_path / "fake-plugin"
        fake_tree.mkdir()
        (fake_tree / "plugin.yaml").write_text(
            "name: test-plugin\nversion: 1.0.0\n", encoding="utf-8"
        )

        # Bypass the actual clone -- the gate fires after manifest parse,
        # but a stub on the clone is fine here; the test asserts the
        # gate's denial message reaches the caller.
        monkeypatch.setattr(
            plugins_cmd, "_clone_plugin_repo",
            lambda tmp_clone, url, rev: _write_clone(fake_tree, tmp_clone, url, rev),
        )

        # If the gate fires first, the scan should NOT run. Patch with a
        # sentinel that asserts on call.
        def scan_must_not_run(*a, **kw):
            raise AssertionError("scan ran -- gate should fire first")

        monkeypatch.setattr(plugins_cmd, "_scan_plugin_tree", scan_must_not_run)

        with pytest.raises(PluginOperationError) as exc:
            plugins_cmd._install_plugin_core("owner/test-plugin", force=False)

        # Gate denial surfaced verbatim; no scan-related text leaks in.
        msg = str(exc.value)
        assert "plugin_install" in msg
        assert "principal" in msg
        assert "Security scan" not in msg

        # Audit log written.
        log_files = list((tmp_path / "cache" / "authority-actions").glob("*.log"))
        assert len(log_files) == 1
        content = log_files[0].read_text(encoding="utf-8")
        # TSV: line includes the action and the target plugin name.
        assert "action=plugin_install" in content
        assert "profile=production" in content
        assert "target=test-plugin" in content

    def test_install_core_proceeds_under_principal_with_mock_clone(
        self, monkeypatch, tmp_path
    ):
        """Principal-mode ``_install_plugin_core`` proceeds past the gate
        (to whatever comes next). We mock the scan via the
        scanner-disabled flag so we don't need a real ScanResult, and
        mock the swap-in to assert the gate's verdict was respected."""
        monkeypatch.setattr(authority, "HERMES_HOME", tmp_path)
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        (tmp_path / "config.yaml").write_text(
            "authority_profile: principal\n", encoding="utf-8"
        )
        authority.reset_cache()

        from hermes_cli import plugins_cmd
        monkeypatch.setattr(plugins_cmd, "get_hermes_home", lambda: tmp_path)

        fake_tree = tmp_path / "fake-plugin"
        fake_tree.mkdir()
        (fake_tree / "plugin.yaml").write_text(
            "name: test-plugin\nversion: 1.0.0\n", encoding="utf-8"
        )

        monkeypatch.setattr(
            plugins_cmd, "_clone_plugin_repo",
            lambda tmp_clone, url, rev: _write_clone(fake_tree, tmp_clone, url, rev),
        )

        # Scan mock: skip scanning entirely (returns None when scanning is
        # disabled).  Wire it via the scanner-disabled flag so we don't
        # need to fabricate a ScanResult.
        monkeypatch.setattr(plugins_cmd, "_scan_on_install_enabled", lambda: False)

        # Swap mock: record that it was called (proves the gate passed).
        swap_calls = []
        monkeypatch.setattr(
            plugins_cmd, "_swap_in_plugin",
            lambda tmp_target, target, backup, old_meta, new_meta: swap_calls.append(
                (tmp_target, target.name, new_meta)
            ) or None,
        )

        try:
            plugins_cmd._install_plugin_core("owner/test-plugin", force=False)
        except PluginOperationError as exc:
            pytest.fail(
                f"gate should have allowed under principal; got: {exc}"
            )

        # The swap was called -- proof the gate passed.
        assert len(swap_calls) == 1
        assert swap_calls[0][1] == "test-plugin"

        # Audit log entry recorded.
        log_files = list((tmp_path / "cache" / "authority-actions").glob("*.log"))
        assert len(log_files) == 1
        content = log_files[0].read_text(encoding="utf-8")
        assert "action=plugin_install" in content
        assert "profile=principal" in content
        assert "target=test-plugin" in content

    def test_pull_plugin_update_denied_under_production(
        self, monkeypatch, tmp_path
    ):
        """``_pull_plugin_update`` (cmd_update path for non-catalog plugins)
        raises under production BEFORE pulling new code onto the host."""
        monkeypatch.setattr(authority, "HERMES_HOME", tmp_path)
        monkeypatch.setattr(authority, "CONFIG_PATH", tmp_path / "config.yaml")
        (tmp_path / "config.yaml").write_text(
            "authority_profile: production\n", encoding="utf-8"
        )
        authority.reset_cache()

        from hermes_cli import plugins_cmd
        monkeypatch.setattr(plugins_cmd, "get_hermes_home", lambda: tmp_path)

        # Sentinel: if the gate passes, the git pull MUST NOT run.
        def pull_must_not_run(*a, **kw):
            raise AssertionError("git pull ran -- gate should fire first")

        monkeypatch.setattr(plugins_cmd, "_git_pull_plugin_dir", pull_must_not_run)

        target = tmp_path / "some-plugin"
        target.mkdir()

        with pytest.raises(PluginOperationError) as exc:
            plugins_cmd._pull_plugin_update(
                target,
                pinned_msg=lambda _rec: "pinned",
                not_git_msg=lambda: "no git",
            )

        msg = str(exc.value)
        assert "plugin_install" in msg
        assert "denied" in msg.lower()

        # Audit log entry.
        log_files = list((tmp_path / "cache" / "authority-actions").glob("*.log"))
        assert len(log_files) == 1
        content = log_files[0].read_text(encoding="utf-8")
        assert "action=plugin_install" in content
        assert "profile=production" in content
        assert "target=some-plugin" in content


# ─── helpers ──────────────────────────────────────────────────────────────


def _write_clone(src: Path, dst: Path, _git_url: str = "", _revision: object = None) -> str:
    """Copy a fake plugin tree to ``dst`` and return a synthetic revision.

    Replaces ``_clone_plugin_repo`` for tests; a real clone needs git +
    network, neither of which we exercise here. The function signature
    matches what ``_install_plugin_core`` expects: ``(tmp_clone, git_url,
    requested_revision)``. The latter two are unused in the test fixture
    (the real flow passes them to ``git clone``).
    """
    import shutil
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True)
    # The returned "revision" is opaque to the gate; the real flow uses
    # git rev-parse, the fake returns a synthetic sha-like string so the
    # metadata bookkeeping downstream has a value.
    return "0" * 40