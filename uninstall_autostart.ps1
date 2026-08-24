$ErrorActionPreference = "Stop"
$startup = [Environment]::GetFolderPath("Startup")
$shortcutPath = Join-Path $startup "Binance Futures Monitor.lnk"
@(
    $shortcutPath,
    (Join-Path $startup "Binance Futures Auto Update.lnk")
) | ForEach-Object {
    if (Test-Path -LiteralPath $_ -PathType Leaf) {
        Remove-Item -LiteralPath $_ -Force
        Write-Output "Autostart shortcut removed: $_"
    }
}
