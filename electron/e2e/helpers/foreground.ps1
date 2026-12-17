param([string]$Action, [long]$Expected)
$ErrorActionPreference = 'Stop'
if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:COMPACT_NATIVE_TEST -ne '1') {
  throw 'Only enabled in the disposable hosted test job.'
}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class Foreground {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
'@
$actual = [Foreground]::GetForegroundWindow().ToInt64()
if ($Action -eq 'read') { Write-Output $actual; exit 0 }
if (!$Expected -or $actual -ne $Expected) { throw 'Test fixture lost foreground' }
switch ($Action) {
  'ask' { [System.Windows.Forms.SendKeys]::SendWait('^+a') }
  'type' { [System.Windows.Forms.SendKeys]::SendWait('x') }
  'reload' { [System.Windows.Forms.SendKeys]::SendWait('^r') }
  'quit' { [System.Windows.Forms.SendKeys]::SendWait('^q') }
  'dismiss' { [System.Windows.Forms.SendKeys]::SendWait('{ESC}') }
  default { throw 'Unexpected input' }
}
