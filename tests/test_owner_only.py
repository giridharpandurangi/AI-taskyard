"""The workspace is yours alone (security audit NV-12)."""

import os
import subprocess
from pathlib import Path

from ai_taskyard.cli import main
from ai_taskyard.doctor import WARN, run_doctor
from ai_taskyard.owner_only import others_can_change


def open_to_others(folder: Path) -> None:
    """Let every account on this computer change `folder` and what is in it."""
    if os.name == "nt":
        icacls = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "icacls.exe"
        # *S-1-5-11 is Authenticated Users: every account that can sign in here.
        subprocess.run(
            [str(icacls), str(folder), "/grant", "*S-1-5-11:(OI)(CI)M"],
            capture_output=True,
            check=True,
        )
    else:
        folder.chmod(0o777)


def test_a_new_workspace_is_yours_alone(tmp_path):
    """Security audit NV-12: a workspace made in a folder other accounts can change (the root
    of a second drive on Windows, say) let them change its config, and so the commands it
    runs as you."""
    shared = tmp_path / "shared"
    shared.mkdir()
    open_to_others(shared)
    assert others_can_change(shared)[0] == ["the workspace folder"]

    workspace = shared / "home"
    assert main(["--workspace", str(workspace), "init"]) == 0
    assert others_can_change(workspace) == ([], [])
    if os.name != "nt":
        assert workspace.stat().st_mode & 0o777 == 0o700


def test_an_existing_folder_is_left_as_it_is_and_doctor_warns(tmp_path):
    workspace = tmp_path / "home"
    workspace.mkdir()
    open_to_others(workspace)
    assert main(["--workspace", str(workspace), "init"]) == 0
    parts, who = others_can_change(workspace)
    assert "the workspace folder" in parts and who

    warnings = [
        finding.message
        for section in run_doctor(workspace)
        if section.title == "Workspace"
        for finding in section.findings
        if finding.level == WARN
    ]
    assert len(warnings) == 1
    assert warnings[0].startswith("other accounts on this computer (")
    assert "can change the workspace folder" in warnings[0]
