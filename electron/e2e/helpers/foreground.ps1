param([string]$Action, [long]$Expected, [long]$Fixture)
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
  'clickFixture' {
    if (!$Fixture -or $Fixture -eq $Expected) { throw 'Missing distinct fixture window' }
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class FixtureClick {
  [StructLayout(LayoutKind.Sequential)]
  public struct Point { public int x, y; }
  [StructLayout(LayoutKind.Sequential)]
  public struct MouseInput {
    public int dx, dy;
    public uint data, flags, time;
    public UIntPtr extraInfo;
  }
  // MOUSEINPUT is the largest member of the native INPUT union.
  [StructLayout(LayoutKind.Sequential)]
  public struct Input { public uint type; public MouseInput mouse; }
  [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr hwnd, ref Point point);
  [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
  [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern bool GetCursorPos(out Point point);
  [DllImport("user32.dll")] static extern uint SendInput(uint count, Input[] inputs, int size);

  public static void Click(IntPtr fixture) {
    // Aim at the fixture's top-left input. Chromium may own a child HWND.
    Point point = new Point { x = 32, y = 18 };
    const uint GA_ROOT = 2;
    if (!ClientToScreen(fixture, ref point) || GetAncestor(WindowFromPoint(point), GA_ROOT) != fixture ||
        !SetCursorPos(point.x, point.y) || !GetCursorPos(out point) ||
        GetAncestor(WindowFromPoint(point), GA_ROOT) != fixture)
      throw new InvalidOperationException("Cannot click an unobscured fixture");
    Input[] click = new Input[2];
    click[0].mouse.flags = 0x0002; // MOUSEEVENTF_LEFTDOWN
    click[1].mouse.flags = 0x0004; // MOUSEEVENTF_LEFTUP
    if (SendInput(2, click, Marshal.SizeOf(typeof(Input))) != 2)
      throw new InvalidOperationException("Fixture click was not delivered");
  }
}
'@
    [FixtureClick]::Click([IntPtr]$Fixture)
  }
  'ask' { [System.Windows.Forms.SendKeys]::SendWait('^+a') }
  'type' { [System.Windows.Forms.SendKeys]::SendWait('x') }
  'reload' { [System.Windows.Forms.SendKeys]::SendWait('^r') }
  'quit' { [System.Windows.Forms.SendKeys]::SendWait('^q') }
  'dismiss' { [System.Windows.Forms.SendKeys]::SendWait('{ESC}') }
  default { throw 'Unexpected input' }
}
