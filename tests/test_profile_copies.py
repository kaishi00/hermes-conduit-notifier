"""Every profile that turns the plugin on runs the main install (profile_copies.py, hermes-conduit#1538)."""
import importlib.util
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("conduit_push_test_profile_copies", ROOT / "profile_copies.py")
profile_copies = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(profile_copies)


def _plugin(path, version, name="conduit_push"):
    path.mkdir(parents=True)
    (path / "plugin.yaml").write_text(f"name: {name}\nversion: {version}\ndescription: test\n")
    (path / "__init__.py").write_text(f"VERSION = {version!r}\n")
    return path


def _profile(root, name, config):
    home = root / "profiles" / name
    home.mkdir(parents=True)
    if config is not None:
        (home / "config.yaml").write_text(config)
    return home


@pytest.fixture
def host(tmp_path):
    root = tmp_path / ".hermes"
    shared = _plugin(root / "plugins" / "conduit_push", "0.123.0")
    return root, shared


def test_a_cloned_profiles_old_copy_is_backed_up_and_linked(host):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push, hindsight]\n  disabled: [cadu-device]\n")
    _plugin(home / "plugins" / "conduit-push", "0.1.0")
    _plugin(home / "plugins" / "hindsight", "1.2.3", name="hindsight")

    changes = profile_copies.sweep(root, shared)

    link = home / "plugins" / "conduit_push"
    assert link.is_symlink() and link.resolve() == shared.resolve()
    assert not (home / "plugins" / "conduit-push").exists()
    backup = home / "plugins-backup" / "conduit-push-0.1.0"
    assert (backup / "plugin.yaml").read_text().startswith("name: conduit_push\nversion: 0.1.0")
    # Another plugin in the folder is left alone.
    assert (home / "plugins" / "hindsight" / "plugin.yaml").exists()
    assert changes == ["profile nahida: moved its own copy (0.1.0) to plugins-backup/conduit-push-0.1.0",
                       "profile nahida: linked to the main install (0.123.0)"]
    # Once linked, nothing more to do.
    assert profile_copies.sweep(root, shared) == []


def test_a_profile_that_enables_the_plugin_without_a_copy_is_linked(host):
    root, shared = host
    home = _profile(root, "coder", "plugins:\n  enabled:\n    - conduit_push\n")
    assert profile_copies.sweep(root, shared) == ["profile coder: linked to the main install (0.123.0)"]
    assert (home / "plugins" / "conduit_push").resolve() == shared.resolve()


def test_profiles_that_dont_turn_it_on_are_left_alone(host):
    root, shared = host
    off = _profile(root, "rei", "plugins:\n  enabled: []\n")
    disabled = _profile(root, "zhongli", "plugins:\n  enabled: [conduit_push]\n  disabled: [conduit_push]\n")
    _plugin(disabled / "plugins" / "conduit-push", "0.1.0")
    unlisted = _profile(root, "raiden", None)
    assert profile_copies.sweep(root, shared) == []
    assert not (off / "plugins").exists()
    assert (disabled / "plugins" / "conduit-push" / "plugin.yaml").exists()
    assert not (unlisted / "plugins").exists()


def test_without_an_allow_list_a_profile_is_left_alone_even_with_a_copy(host):
    """notifier#1393: Hermes' plugins are opt-in, so a config with no
    allow-list doesn't run the plugin, and its copy is none of the sweep's."""
    root, shared = host
    home = _profile(root, "kept", "model: x\n")
    copy = _plugin(home / "plugins" / "conduit_push", "0.50.0")
    _profile(root, "bare", "model: x\n")
    assert profile_copies.sweep(root, shared) == []
    assert not copy.is_symlink() and (copy / "plugin.yaml").read_text().count("0.50.0") == 1
    assert not (home / "plugins-backup").exists()
    assert profile_copies.enables(root / "profiles" / "kept") is False
    assert profile_copies.enables(_profile(root, "on", "plugins:\n  enabled: [conduit_push]\n")) is True


def test_a_second_backup_of_the_same_version_gets_its_own_name(host):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    _plugin(home / "plugins-backup" / "conduit-push-0.1.0", "0.1.0")
    _plugin(home / "plugins" / "conduit-push", "0.1.0")
    profile_copies.sweep(root, shared)
    assert (home / "plugins-backup" / "conduit-push-0.1.0-2" / "plugin.yaml").exists()


def test_where_no_link_can_be_made_the_main_install_is_copied_and_kept_current(host):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    (shared / ".git").mkdir()

    def refuse(_source, _target):
        raise OSError("symbolic links need privileges here")

    assert profile_copies.sweep(root, shared, link=refuse) == [
        "profile nahida: copied the main install (0.123.0), as no link could be made"]
    copy = home / "plugins" / "conduit_push"
    assert not copy.is_symlink() and (copy / profile_copies.COPY_MARKER).exists()
    assert not (copy / ".git").exists()
    assert profile_copies.sweep(root, shared, link=refuse) == []
    # An update moves the main install ahead: the copy is ours, so it's replaced, not backed up.
    (shared / "plugin.yaml").write_text("name: conduit_push\nversion: 0.124.0\n")
    assert profile_copies.sweep(root, shared, link=refuse) == [
        "profile nahida: removed its outdated copy of the main install",
        "profile nahida: copied the main install (0.124.0), as no link could be made"]
    assert "0.124.0" in (copy / "plugin.yaml").read_text()
    assert not (home / "plugins-backup").exists()


def test_a_name_taken_by_something_else_is_left_alone(host):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    elsewhere = _plugin(root / "elsewhere" / "conduit_push", "0.123.0")
    (home / "plugins").mkdir()
    os.symlink(elsewhere, home / "plugins" / "conduit_push")
    assert profile_copies.sweep(root, shared) == []
    assert (home / "plugins" / "conduit_push").resolve() == elsewhere.resolve()


def test_only_the_main_install_is_shared(host):
    root, _ = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    own = _plugin(home / "plugins" / "conduit-push", "0.1.0")
    # A dashboard running a profile's own copy points nobody at it.
    assert profile_copies.sweep(root, own) == []
    assert (own / "plugin.yaml").exists()


def test_one_profile_that_fails_doesnt_stop_the_others(host, monkeypatch):
    root, shared = host
    _profile(root, "a", "plugins:\n  enabled: [conduit_push]\n")
    b = _profile(root, "b", "plugins:\n  enabled: [conduit_push]\n")
    real = profile_copies._point_profile

    def flaky(home, *args):
        if home.name == "a":
            raise PermissionError("read-only")
        return real(home, *args)

    monkeypatch.setattr(profile_copies, "_point_profile", flaky)
    assert profile_copies.sweep(root, shared) == ["profile b: linked to the main install (0.123.0)"]
    assert (b / "plugins" / "conduit_push").is_symlink()


def test_links_are_made_as_folder_links(host, monkeypatch):
    # Windows makes a file link unless told otherwise, and a file link to a folder loads nothing.
    root, shared = host
    _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    calls = []
    real = os.symlink

    def symlink(source, target, target_is_directory=False):
        calls.append(target_is_directory)
        real(source, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(profile_copies.os, "symlink", symlink)
    assert profile_copies.sweep(root, shared) == ["profile nahida: linked to the main install (0.123.0)"]
    assert calls == [True]


def test_a_link_that_doesnt_open_as_a_folder_falls_back_to_a_copy(host, tmp_path):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    (tmp_path / "a-file").write_text("not a folder")

    def file_link(_source, target):
        os.symlink(tmp_path / "a-file", target)

    assert profile_copies.sweep(root, shared, link=file_link) == [
        "profile nahida: copied the main install (0.123.0), as no link could be made"]
    assert (home / "plugins" / "conduit_push" / profile_copies.COPY_MARKER).exists()


def test_a_profiles_own_newer_copy_is_left_alone(host):
    root, shared = host
    home = _profile(root, "beta", "plugins:\n  enabled: [conduit_push]\n")
    _plugin(home / "plugins" / "conduit_push", "0.124.1")
    assert profile_copies.sweep(root, shared) == []
    assert not (home / "plugins" / "conduit_push").is_symlink()
    assert not (home / "plugins-backup").exists()


def test_a_profile_whose_config_cant_be_read_is_left_alone(host):
    root, shared = host
    home = _profile(root, "broken", "plugins: [unclosed\n")
    _plugin(home / "plugins" / "conduit-push", "0.1.0")
    assert profile_copies.sweep(root, shared) == []
    assert (home / "plugins" / "conduit-push" / "plugin.yaml").exists()


def test_a_copy_that_fails_partway_leaves_the_profiles_own_copy_in_place(host, monkeypatch):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    _plugin(home / "plugins" / "conduit-push", "0.1.0")

    def refuse(_source, _target):
        raise OSError("no links here")

    def disk_full(source, target, **kwargs):
        pathlib.Path(target).mkdir()
        (pathlib.Path(target) / "plugin.yaml").write_text("name: conduit_push\n")
        raise OSError("No space left on device")

    monkeypatch.setattr(profile_copies.shutil, "copytree", disk_full)
    assert profile_copies.sweep(root, shared, link=refuse) == []
    assert (home / "plugins" / "conduit-push" / "plugin.yaml").read_text().startswith("name: conduit_push\nversion: 0.1.0")
    assert not (home / "plugins" / "conduit_push").exists()
    assert not (home / "plugins-backup").exists()
    assert not [p for p in home.iterdir() if p.name.startswith(profile_copies._INCOMING)]


def test_what_a_dead_sweep_left_behind_is_cleared(host):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    old = _plugin(home / f"{profile_copies._INCOMING}1-1", "0.123.0")
    recent = _plugin(home / f"{profile_copies._INCOMING}2-2", "0.123.0")
    os.utime(old, (0, 0))
    profile_copies.sweep(root, shared)
    assert not old.exists() and recent.exists()
    assert (home / "plugins" / "conduit_push").is_symlink()


def test_the_plugin_points_profiles_only_from_the_main_home(host, monkeypatch):
    from test_chat_on_screen import plugin  # loads the plugin package with Hermes stubbed

    root, shared = host
    _profile(root, "coder", "plugins:\n  enabled: [conduit_push]\n")
    calls = []
    monkeypatch.setattr(plugin.profile_copies, "sweep_quietly", lambda *args: calls.append(args))
    started = []
    monkeypatch.setattr(plugin.bot_chat_adopt, "start", lambda root: started.append(root))
    monkeypatch.setattr(sys.modules["hermes_constants"], "get_default_hermes_root", lambda: root, raising=False)
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: root / "profiles" / "coder")
    plugin._point_profiles_here()
    assert calls == []
    monkeypatch.setattr(plugin, "get_hermes_home", lambda: root)
    plugin._point_profiles_here()
    assert calls == [(root, pathlib.Path(plugin.__file__).parent)]
    assert started == [root]  # the Bot Chat move sweep, from the main home's copy only
    # On a managed host (CONDUIT_PUSH_MANAGED or hermes_cli.config.is_managed),
    # profile symlinking is skipped while bot_chat_adopt still runs.
    calls.clear()
    started.clear()
    monkeypatch.setenv("CONDUIT_PUSH_MANAGED", "The Farm")
    plugin._point_profiles_here()
    assert calls == [] and started == [root]
    calls.clear()
    started.clear()
    monkeypatch.delenv("CONDUIT_PUSH_MANAGED", raising=False)
    import types
    cfg = types.ModuleType("hermes_cli.config")
    cfg.is_managed = lambda: True
    pkg = types.ModuleType("hermes_cli")
    pkg.config = cfg
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", cfg)
    plugin._point_profiles_here()
    assert calls == [] and started == [root]


def test_a_swap_that_fails_at_the_end_puts_the_profiles_own_copy_back(host, monkeypatch):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    _plugin(home / "plugins" / "conduit_push", "0.1.0")
    real = pathlib.Path.rename

    def rename(self, target):
        if self.name.startswith(profile_copies._INCOMING):
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(pathlib.Path, "rename", rename)
    assert profile_copies.sweep(root, shared) == []
    copy = home / "plugins" / "conduit_push"
    assert not copy.is_symlink() and "0.1.0" in (copy / "plugin.yaml").read_text()
    assert not list((home / "plugins-backup").iterdir())


def test_a_move_that_fails_partway_puts_back_what_it_moved(host, monkeypatch):
    root, shared = host
    home = _profile(root, "nahida", "plugins:\n  enabled: [conduit_push]\n")
    _plugin(home / "plugins" / "conduit-push", "0.1.0")
    _plugin(home / "plugins" / "conduit_push", "0.2.0")
    real = pathlib.Path.rename

    def rename(self, target):
        if self.name == "conduit_push" and self.parent.name == "plugins":
            raise PermissionError("locked")
        return real(self, target)

    monkeypatch.setattr(pathlib.Path, "rename", rename)
    assert profile_copies.sweep(root, shared) == []
    assert "0.1.0" in (home / "plugins" / "conduit-push" / "plugin.yaml").read_text()
    assert "0.2.0" in (home / "plugins" / "conduit_push" / "plugin.yaml").read_text()
    assert not list((home / "plugins-backup").iterdir())


def test_a_profiles_own_pre_release_copy_is_left_alone(host):
    root, shared = host
    home = _profile(root, "beta", "plugins:\n  enabled: [conduit_push]\n")
    _plugin(home / "plugins" / "conduit_push", "0.124.0rc1")
    assert profile_copies.sweep(root, shared) == []
    assert not (home / "plugins" / "conduit_push").is_symlink()


def test_a_profile_whose_plugins_folder_is_the_main_one_is_left_alone(host):
    root, shared = host
    home = _profile(root, "shared", "plugins:\n  enabled: [conduit_push]\n")
    os.symlink(root / "plugins", home / "plugins")
    other = _profile(root, "inner", "plugins:\n  enabled: [conduit_push]\n")
    (other / "plugins").mkdir()
    os.symlink(root / "plugins", other / "plugins" / "all")
    assert profile_copies.sweep(root, shared) == ["profile inner: linked to the main install (0.123.0)"]
    assert (shared / "plugin.yaml").exists() and not shared.is_symlink()
    assert not (home / "plugins-backup").exists()


def test_link_profile_links_a_fresh_profile_whatever_its_config_says(host):
    # Conduit's Turn On links first, then runs `hermes -p <name> plugins enable`,
    # which finds only a plugin in the profile's own folder (hermes-conduit#2803).
    root, shared = host
    fresh = _profile(root, "furina", "plugins:\n  enabled: []\n")
    assert not profile_copies.holds_plugin(fresh, shared)

    assert profile_copies.link_profile(root, shared, fresh) == ["profile furina: linked to the main install (0.123.0)"]

    assert (fresh / "plugins" / "conduit_push").resolve() == shared.resolve()
    assert profile_copies.holds_plugin(fresh, shared)
    assert profile_copies.link_profile(root, shared, fresh) == []
    # The config is Hermes' enable's to write, not this.
    assert (fresh / "config.yaml").read_text() == "plugins:\n  enabled: []\n"


def test_link_profile_keeps_what_isnt_ours_and_refuses_a_profiles_own_install(host, tmp_path):
    root, shared = host
    other = _profile(root, "kaveh", None)
    _plugin(other / "plugins" / "conduit_push", "1.0.0", name="something-else")
    assert profile_copies.link_profile(root, shared, other) == []
    assert not profile_copies.holds_plugin(other, shared)

    newer = _profile(root, "alhaitham", None)
    _plugin(newer / "plugins" / "conduit_push", "9.0.0")
    assert profile_copies.link_profile(root, shared, newer) == []
    assert profile_copies.holds_plugin(newer, shared)

    elsewhere = _plugin(tmp_path / "copy" / "conduit_push", "0.123.0")
    assert profile_copies.link_profile(root, elsewhere, other) is None


def test_holds_plugin_counts_a_copy_under_another_folder_name(host):
    root, shared = host
    home = _profile(root, "nilou", None)
    _plugin(home / "plugins" / "conduit-push", "0.1.0")
    assert profile_copies.holds_plugin(home, shared)
    other = _profile(root, "dehya", None)
    _plugin(other / "plugins" / "hindsight", "1.0.0", name="hindsight")
    assert not profile_copies.holds_plugin(other, shared)
