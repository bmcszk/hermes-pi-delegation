"""--auto-approve is a flag the permission-system extension registers itself.

Passing it unconditionally couples every dispatch to an extension the agent dir
may not have (probe: `pi --no-extensions --auto-approve` -> "Unknown option").
"""

import json
from pathlib import Path

from client_permissions import permission_flags

PACKAGE = "npm:@gotgenes/pi-permission-system"


def agent_dir_with(tmp_path: Path, packages: list[str], config: dict | None = None) -> Path:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / "settings.json").write_text(json.dumps({"packages": packages}), encoding="utf-8")
    if config is not None:
        extension_dir = agent_dir / "extensions" / "pi-permission-system"
        extension_dir.mkdir(parents=True)
        (extension_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return agent_dir


class TestSettingsDecide:
    def test_package_without_extension_config_passes_the_flag(self, tmp_path):
        # given an agent dir that installs the permission system, no config file yet
        agent_dir = agent_dir_with(tmp_path, [PACKAGE])

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then the flag rides, because the extension is installed
        assert flags == ["--auto-approve"]

    def test_package_absent_omits_the_flag(self, tmp_path):
        # given an agent dir whose packages never mention the permission system
        agent_dir = agent_dir_with(tmp_path, ["npm:@keenable/pi-search"])

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then no flag is passed: pi would die on an unknown option
        assert flags == []

    def test_other_registry_prefix_still_passes_the_flag(self, tmp_path):
        # given the same extension installed under a different registry prefix
        agent_dir = agent_dir_with(tmp_path, ["github:someone/pi-permission-system"])

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then the prefix does not matter, only the extension name
        assert flags == ["--auto-approve"]

    def test_unreadable_settings_pass_the_flag(self, tmp_path):
        # given a settings path that cannot be read at all
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "settings.json").mkdir()

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then the flag rides: a wrong flag dies fast in the spawn poll, a
        # missing flag with the extension present stalls the worker silently
        assert flags == ["--auto-approve"]

    def test_unparsable_settings_pass_the_flag(self, tmp_path):
        # given a settings file that is not JSON
        agent_dir = tmp_path / "agent"
        agent_dir.mkdir()
        (agent_dir / "settings.json").write_text("{not json", encoding="utf-8")

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then the flag rides, for the same fail-toward-flag reason
        assert flags == ["--auto-approve"]

    def test_default_agent_dir_without_settings_passes_the_flag(self):
        # given no agent dir argument and an isolated HOME carrying no pi agent dir
        # when the caller asks for permission flags
        flags = permission_flags(None)

        # then the flag rides, because the settings read failed
        assert flags == ["--auto-approve"]


class TestConfigDecides:
    def test_disabled_extension_omits_the_flag(self, tmp_path):
        # given the package installed and its master switch turned off
        agent_dir = agent_dir_with(tmp_path, [PACKAGE], config={"enabled": False})

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then no flag is passed: the extension is off, so the flag is unknown
        assert flags == []

    def test_enabled_extension_passes_the_flag(self, tmp_path):
        # given the package installed and its master switch explicitly on
        agent_dir = agent_dir_with(tmp_path, [PACKAGE], config={"enabled": True})

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then the flag rides
        assert flags == ["--auto-approve"]

    def test_unreadable_extension_config_keeps_the_flag(self, tmp_path):
        # given the package installed and a config file that is not JSON
        agent_dir = agent_dir_with(tmp_path, [PACKAGE])
        extension_dir = agent_dir / "extensions" / "pi-permission-system"
        extension_dir.mkdir(parents=True)
        (extension_dir / "config.json").write_text("", encoding="utf-8")

        # when the caller asks for permission flags
        flags = permission_flags(str(agent_dir))

        # then the installed package still wins: the master switch was never
        # readable as off, so the flag rides
        assert flags == ["--auto-approve"]
