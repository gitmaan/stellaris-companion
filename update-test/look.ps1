param($out, $keys)
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Get-Process | Where-Object { $_.ProcessName -match 'Stellaris|Setup|Un_|elevate|consent' -or $_.MainWindowTitle } | ForEach-Object { "$($_.Id) $($_.ProcessName) | $($_.MainWindowTitle)" }
$b = [System.Windows.Forms.SystemInformation]::VirtualScreen
$i = New-Object System.Drawing.Bitmap $b.Width, $b.Height
[System.Drawing.Graphics]::FromImage($i).CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size)
$i.Save($out)
if ($keys) {
  $p = Get-Process | Where-Object { $_.ProcessName -match 'Setup' -and $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if ($p) { (New-Object -ComObject WScript.Shell).AppActivate($p.Id) | Out-Null; Start-Sleep -Milliseconds 400; [System.Windows.Forms.SendKeys]::SendWait($keys); "sent $keys to $($p.MainWindowTitle)" }
}
