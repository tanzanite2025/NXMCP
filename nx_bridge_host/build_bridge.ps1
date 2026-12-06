param(
    [string]$NxBaseDir = $env:UGII_BASE_DIR
)

$ErrorActionPreference = "Stop"

if (-not $NxBaseDir -or -not (Test-Path $NxBaseDir)) {
    $candidates = @(
        "E:\Program Files\Siemens\NX2312",
        "C:\Program Files\Siemens\NX2312",
        "D:\Program Files\Siemens\NX2312",
        "E:\Program Files\Siemens\NX2406",
        "C:\Program Files\Siemens\NX2406"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) {
            $NxBaseDir = $c
            break
        }
    }
}

if (-not $NxBaseDir -or -not (Test-Path $NxBaseDir)) {
    throw "[CRITICAL] Unable to locate Siemens NX installation. Set UGII_BASE_DIR or pass -NxBaseDir."
}

$managedDir = Join-Path $NxBaseDir "NXBIN\managed"
$nxDlls = @(
    (Join-Path $managedDir "NXOpen.dll"),
    (Join-Path $managedDir "NXOpen.UF.dll"),
    (Join-Path $managedDir "NXOpen.Utilities.dll"),
    (Join-Path $managedDir "NXOpenUI.dll")
)
foreach ($dll in $nxDlls) {
    if (-not (Test-Path $dll)) {
        throw "[CRITICAL] Missing NX managed assembly: $dll"
    }
}

$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $csc)) {
    throw "[CRITICAL] .NET Framework C# compiler not found at $csc"
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$csMain = Join-Path $scriptDir "NXMCPBridge.cs"
$csUndo = Join-Path $scriptDir "UndoRedoManager.cs"
$outDll = Join-Path $scriptDir "NXMCPBridge.dll"
$startupDir = Join-Path $scriptDir "ugii_user_dir\startup"
New-Item -ItemType Directory -Force -Path $startupDir | Out-Null
$startupDll = Join-Path $startupDir "NXMCPBridge.dll"

$argsList = @(
    "/nologo",
    "/target:library",
    "/platform:x64",
    "/optimize+",
    "/out:$outDll",
    "/reference:$($nxDlls[0])",
    "/reference:$($nxDlls[1])",
    "/reference:$($nxDlls[2])",
    "/reference:$($nxDlls[3])",
    "/reference:System.Windows.Forms.dll",
    "/reference:System.Web.Extensions.dll",
    $csMain,
    $csUndo
)

& $csc @argsList
if ($LASTEXITCODE -ne 0) {
    throw "[CRITICAL] csc.exe failed with exit code $LASTEXITCODE"
}

Copy-Item -Force $outDll $startupDll
Write-Output "BUILD_BRIDGE_OK: $outDll"
Write-Output "STARTUP_COPY_OK: $startupDll"
