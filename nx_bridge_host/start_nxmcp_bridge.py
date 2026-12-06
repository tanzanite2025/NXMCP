"""Run this Journal inside an open Siemens NX window (Alt+F8) to start live NXMCP takeover."""
import os
import NXOpen


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    dll_path = os.path.join(here, "NXMCPBridge.dll")
    runner_path = os.path.join(here, "nx_python_runner.py")
    if not os.path.exists(dll_path):
        raise FileNotFoundError(f"[CRITICAL] NXMCPBridge.dll not found at {dll_path}. Run build_bridge.ps1 first.")
    if not os.path.exists(runner_path):
        raise FileNotFoundError(f"[CRITICAL] nx_python_runner.py not found at {runner_path}.")

    port = int(os.environ.get("NXMCP_PORT", "18312"))
    session = NXOpen.Session.GetSession()
    session.ExecuteWithStringArguments(dll_path, "StartBridge", [runner_path, str(port)])

    try:
        ui = NXOpen.UI.GetUI()
        ui.NXMessageBox.Show(
            "NXMCP Live Bridge",
            NXOpen.NXMessageBox.DialogType.Information,
            f"NXMCP 实时接管已启动！\n监听地址: 127.0.0.1:{port}\n现在可以直接在 Antigravity / Codex / Cursor 等工具中操控当前 NX 窗口。",
        )
    except Exception:
        print(f"NXMCP_BRIDGE_STARTED: 127.0.0.1:{port}")


def GetUnloadOption(dummy):
    return NXOpen.Session.LibraryUnloadOption.AtTermination


if __name__ == "__main__":
    main()
