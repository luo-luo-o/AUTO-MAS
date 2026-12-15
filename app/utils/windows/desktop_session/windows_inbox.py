"""只在 Windows 受信任的安装路径中识别内置进程。"""

from pathlib import PureWindowsPath

_WIDGETS = frozenset({"widgets.exe", "widgetservice.exe", "widgetboard.exe"})
_SYSTEM32 = frozenset(
    {"shellhost.exe", "systemsettingsbroker.exe", "useroobebroker.exe", "mobsync.exe"}
)
VERIFIED_INBOX_NAMES = (
    _WIDGETS
    | _SYSTEM32
    | {
        "chsime.exe",
        "defendersessionhelper.exe",
        "crossdeviceresume.exe",
        "searchapp.exe",
    }
)


def verified_inbox_path(
    name: str,
    executable: str,
    *,
    system_root: str,
    program_files: str | None,
    program_data: str | None,
) -> bool:
    path = PureWindowsPath(executable)
    if not path.is_absolute() or ".." in path.parts or path.name.casefold() != name:
        return False

    windows = PureWindowsPath(system_root)
    match name:
        case "chsime.exe":
            return path.parent == windows / "System32/InputMethod/CHS"
        case "defendersessionhelper.exe":
            if not program_data:
                return False
            platform = (
                PureWindowsPath(program_data) / "Microsoft/Windows Defender/Platform"
            )
            return path.is_relative_to(platform)
        case "crossdeviceresume.exe":
            return path.parent == (
                windows / "SystemApps/MicrosoftWindows.Client.CBS_cw5n1h2txyewy"
            )
        case "shellhost.exe" | "searchapp.exe":
            if path.is_relative_to(windows / "SystemApps"):
                return True
        case "useroobebroker.exe":
            if path.parent == windows / "System32/oobe":
                return True

    if name in _SYSTEM32:
        return path.parent in {windows, windows / "System32", windows / "SysWOW64"}
    if name not in _WIDGETS or not program_files:
        return False

    windows_apps = PureWindowsPath(program_files) / "WindowsApps"
    if not path.is_relative_to(windows_apps):
        return False
    parts = path.relative_to(windows_apps).parts
    if len(parts) not in (2, 3):
        return False
    package, *subdirs, _ = (part.casefold() for part in parts)
    # Package full name: Name_Version_Architecture_ResourceId_PublisherId.
    identity = package.split("_")
    if len(identity) != 5:
        return False
    family, version, architecture, resource, publisher = identity
    if not version or not architecture or resource:
        return False
    if (family, publisher) == (
        "microsoftwindows.client.webexperience",
        "cw5n1h2txyewy",
    ):
        return not subdirs or (
            subdirs == ["dashboard"] and name in {"widgets.exe", "widgetservice.exe"}
        )
    return (
        (family, publisher) == ("microsoft.widgetsplatformruntime", "8wekyb3d8bbwe")
        and subdirs == ["widgetservice"]
        and name == "widgetservice.exe"
    )
