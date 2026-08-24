$ErrorActionPreference = "Stop"
$startup = [Environment]::GetFolderPath("Startup")
$shortcutPath = Join-Path $startup "Binance Futures Monitor.lnk"
if (Test-Path -LiteralPath $shortcutPath -PathType Leaf) {
    Remove-Item -LiteralPath $shortcutPath -Force
    Write-Output "Autostart shortcut removed: $shortcutPath"
} else {
    Write-Output "Autostart is already not installed."
}
