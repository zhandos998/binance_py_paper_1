param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath
)

$ErrorActionPreference = "Stop"
$project = (Resolve-Path -LiteralPath $ProjectPath).Path.TrimEnd("\")
$venvPythonw = Join-Path $project ".venv\Scripts\pythonw.exe"
$launcher = Join-Path $project "background_launcher.py"
$updater = Join-Path $project "auto_update.py"
if (-not (Test-Path -LiteralPath $venvPythonw -PathType Leaf)) {
    throw "Python virtual environment not found. Run setup.cmd first."
}
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "Not found: $launcher."
}
if (-not (Test-Path -LiteralPath $updater -PathType Leaf)) {
    throw "Not found: $updater."
}

$startup = [Environment]::GetFolderPath("Startup")
if ([string]::IsNullOrWhiteSpace($startup)) {
    throw "Windows did not return the current user's Startup folder."
}
$shortcutPath = Join-Path $startup "Binance Futures Monitor.lnk"
if (Test-Path -LiteralPath $shortcutPath -PathType Leaf) {
    Remove-Item -LiteralPath $shortcutPath -Force
}
$shell = New-Object -ComObject WScript.Shell
$updaterShortcutPath = Join-Path $startup "Binance Futures Auto Update.lnk"
$updaterShortcut = $shell.CreateShortcut($updaterShortcutPath)
$updaterShortcut.TargetPath = $venvPythonw
$updaterShortcut.Arguments = '"' + $updater + '" watch'
$updaterShortcut.WorkingDirectory = $project
$updaterShortcut.WindowStyle = 7
$updaterShortcut.Description = "Safe Git updater for Binance Futures monitor (current user)"
$updaterShortcut.Save()

$updaterArguments = '"' + $updater + '" watch'
Start-Process -FilePath $venvPythonw -ArgumentList $updaterArguments -WorkingDirectory $project -WindowStyle Hidden

Write-Output "Safe Git-first autostart installed for the current user:"
Write-Output $updaterShortcutPath
