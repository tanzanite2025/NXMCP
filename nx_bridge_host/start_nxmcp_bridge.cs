using System;
using System.IO;
using NXOpen;

public class NXJournal
{
    private static string ResolveBridgeDir()
    {
        string envDir = Environment.GetEnvironmentVariable("NXMCP_DIR");
        if (!string.IsNullOrEmpty(envDir))
        {
            string cand = Path.Combine(envDir, "nx_bridge_host");
            if (File.Exists(Path.Combine(cand, "NXMCPBridge.dll"))) return cand;
            if (File.Exists(Path.Combine(envDir, "NXMCPBridge.dll"))) return envDir;
        }
        string cwd = Directory.GetCurrentDirectory();
        if (File.Exists(Path.Combine(cwd, "NXMCPBridge.dll"))) return cwd;
        string sub = Path.Combine(cwd, "nx_bridge_host");
        if (File.Exists(Path.Combine(sub, "NXMCPBridge.dll"))) return sub;
        throw new DirectoryNotFoundException(
            "[CRITICAL] Cannot locate NXMCP nx_bridge_host directory. Set environment variable NXMCP_DIR or run start_nxmcp_bridge.py instead."
        );
    }

    public static void Main(string[] args)
    {
        string bridgeDir = ResolveBridgeDir();
        string dllPath = Path.Combine(bridgeDir, "NXMCPBridge.dll");
        string runnerPath = Path.Combine(bridgeDir, "nx_python_runner.py");
        string port = Environment.GetEnvironmentVariable("NXMCP_PORT");
        if (string.IsNullOrEmpty(port)) port = "18312";

        Session session = Session.GetSession();
        session.ExecuteWithStringArguments(dllPath, "StartBridge", new string[] { runnerPath, port });
        try
        {
            UI.GetUI().NXMessageBox.Show(
                "NXMCP Live Bridge",
                NXMessageBox.DialogType.Information,
                "NXMCP 实时接管已启动！\n监听端口: 127.0.0.1:" + port + "\n现在可以直接从 Antigravity / Codex / Cursor 控制当前 NX 窗口。"
            );
        }
        catch { }
    }

    public static int GetUnloadOption(string dummy)
    {
        return (int)Session.LibraryUnloadOption.AtTermination;
    }
}
