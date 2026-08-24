param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath
)

$ErrorActionPreference = "Stop"
$project = (Resolve-Path -LiteralPath $ProjectPath).Path.TrimEnd("\")
$venvPythonw = Join-Path $project ".venv\Scripts\pythonw.exe"
$venvConfig = Join-Path $project ".venv\pyvenv.cfg"
$launcher = Join-Path $project "background_launcher.py"
if (-not (Test-Path -LiteralPath $venvPythonw -PathType Leaf) -or
    -not (Test-Path -LiteralPath $venvConfig -PathType Leaf)) {
    throw "Python virtual environment not found. Run setup.cmd first."
}
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "Not found: $launcher."
}

$configLines = Get-Content -LiteralPath $venvConfig -Encoding UTF8
$executablePrefix = "executable = "
$homePrefix = "home = "
$executableLine = $configLines | Where-Object { $_ -like "executable = *" } | Select-Object -First 1
if ($executableLine) {
    $basePython = $executableLine.Substring($executablePrefix.Length).Trim()
    $pythonw = Join-Path (Split-Path -Parent $basePython) "pythonw.exe"
} else {
    $homeLine = $configLines | Where-Object { $_ -like "home = *" } | Select-Object -First 1
    if (-not $homeLine) {
        throw "Cannot find the base Python path in $venvConfig."
    }
    $pythonw = Join-Path ($homeLine.Substring($homePrefix.Length).Trim()) "pythonw.exe"
}
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw "Base pythonw.exe not found: $pythonw"
}

$startup = [Environment]::GetFolderPath("Startup")
if ([string]::IsNullOrWhiteSpace($startup)) {
    throw "Windows did not return the current user's Startup folder."
}
$shortcutPath = Join-Path $startup "Binance Futures Monitor.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '"' + $launcher + '"'
$shortcut.WorkingDirectory = $project
$shortcut.WindowStyle = 7
$shortcut.Description = "Binance Futures paper/demo monitor (current user)"
$shortcut.Save()

Write-Output "Autostart installed for the current user:"
Write-Output $shortcutPath
