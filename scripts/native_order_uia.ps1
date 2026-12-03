# Scoped UIA adapter for TASK-036. Dot-source using Windows PowerShell 5.1.
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class OmniPracticeDesktop {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr hwnd, int x, int y, int w, int h, bool repaint);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern bool GetUserObjectInformation(IntPtr obj, int index, StringBuilder value, int length, out int needed);
    public static bool IsDefaultInputDesktop() {
        IntPtr desktop = OpenInputDesktop(0, false, 1);
        if (desktop == IntPtr.Zero) return false;
        try {
            StringBuilder name = new StringBuilder(128);
            int needed;
            return GetUserObjectInformation(desktop, 2, name, 256, out needed) && name.ToString() == "Default";
        } finally { CloseDesktop(desktop); }
    }
}
'@

function Assert-OrderScope($Target) {
    if (![OmniPracticeDesktop]::IsDefaultInputDesktop()) { throw 'desktop_unavailable: input desktop is locked or unavailable' }
    if ([OmniPracticeDesktop]::GetAsyncKeyState(27) -lt 0) { throw 'stopped: Escape was held' }
    $Target.Process.Refresh()
    if ($Target.Process.HasExited -or $Target.Process.MainWindowHandle -ne $Target.Handle -or
        [OmniPracticeDesktop]::GetForegroundWindow() -ne $Target.Handle) {
        throw 'focus_drift: the approved practice window is no longer active'
    }
    $root = [Windows.Automation.AutomationElement]::FromHandle($Target.Handle)
    if ($root.Current.ProcessId -ne $Target.Process.Id -or $root.Current.Name -cne $Target.Title -or
        $root.Current.AutomationId -cne 'omni-native-order-v1') { throw 'version_incompatible: unexpected window identity' }
    return $root
}

function Find-OrderControl($Target, [string]$Id, [Windows.Automation.ControlType]$Role) {
    $root = Assert-OrderScope $Target
    $condition = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, $Id)
    $matches = $root.FindAll([Windows.Automation.TreeScope]::Descendants, $condition)
    if ($matches.Count -ne 1) { throw 'control_missing_or_ambiguous: expected one control' }
    $control = $matches.Item(0)
    if ($control.Current.IsPassword) { throw 'sensitive_control: password controls are excluded' }
    if ($control.Current.ControlType -ne $Role -or !$control.Current.IsEnabled -or $control.Current.IsOffscreen) {
        throw 'control_unavailable: role, visibility or enabled state changed'
    }
    return $control
}

function Get-OrderValue($Target, [string]$Id) {
    $control = Find-OrderControl $Target $Id ([Windows.Automation.ControlType]::Edit)
    return $control.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
}

function Set-OrderValue($Target, [string]$Id, [string]$Value) {
    $pattern = Get-OrderValue $Target $Id
    if ($pattern.Current.IsReadOnly) { throw 'control_unavailable: field is read only' }
    [void](Assert-OrderScope $Target)
    $pattern.SetValue($Value)
    if ((Get-OrderValue $Target $Id).Current.Value -cne $Value) { throw 'field_not_verified: readback did not match' }
}

function Get-OrderReceipt($Target) {
    return (Find-OrderControl $Target 'receipt' ([Windows.Automation.ControlType]::Text)).Current.Name
}

function New-NativeOrderTemplate($Target, [string]$Before) {
    $product = (Get-OrderValue $Target 'product').Current.Value
    $quantity = (Get-OrderValue $Target 'quantity').Current.Value
    $after = Get-OrderReceipt $Target
    if ($after -eq $Before -or $after -cnotmatch '^OK\|[0-9a-f]{32}\|' -or
        !$after.EndsWith("|$product|$quantity", [StringComparison]::Ordinal)) {
        throw 'recording_incomplete: submit the approved synthetic form before saving a template'
    }
    return @{
        format = 'mokoa.flow-template'; version = 1; templateVersion = 1
        name = 'Native synthetic order'; formKey = 'native-order'; formVersionAtRecord = 1
        scope = 'windows_uia:native-order'
        steps = @(
            @{ stepId = 's1'; kind = 'field'; controlKey = 'native-order.product'; slot = 'productName'; preconditions = @() },
            @{ stepId = 's2'; kind = 'field'; controlKey = 'native-order.quantity'; slot = 'quantity'; preconditions = @() },
            @{ stepId = 's3'; kind = 'action'; actionId = 'submit_form'; preconditions = @() }
        )
    }
}

function Invoke-NativeOrderReplay($Target, $Template, [string]$ProductName, [string]$Quantity, [switch]$Approved) {
    if ($Template.format -cne 'mokoa.flow-template' -or $Template.version -ne 1 -or
        $Template.formKey -cne 'native-order' -or $Template.formVersionAtRecord -ne 1 -or
        $Template.scope -cne 'windows_uia:native-order' -or $Template.steps.Count -ne 3) { throw 'version_incompatible: unsupported template' }
    $first, $second, $last = $Template.steps
    if ($first.kind -cne 'field' -or $first.controlKey -cne 'native-order.product' -or $first.slot -cne 'productName' -or
        $second.kind -cne 'field' -or $second.controlKey -cne 'native-order.quantity' -or $second.slot -cne 'quantity' -or
        $last.kind -cne 'action' -or $last.actionId -cne 'submit_form' -or
        @($Template.steps | Where-Object { $_.preconditions.Count }).Count) { throw 'invalid_template: only the reviewed form actions are supported' }
    if ($ProductName -notmatch '^[^|\r\n]{1,100}$' -or !$ProductName.Trim() -or $Quantity -notmatch '^[1-9][0-9]{0,3}$') { throw 'invalid_row: supply a single synthetic product and positive quantity' }
    if (!$Approved) { return @{ status = 'preview'; target = $Target.Title; productName = $ProductName; quantity = $Quantity; action = 'submit_form' } }
    $before = Get-OrderReceipt $Target
    $submitStarted = $false
    try {
        Set-OrderValue $Target 'product' $ProductName
        Set-OrderValue $Target 'quantity' $Quantity
        $control = Find-OrderControl $Target 'submit' ([Windows.Automation.ControlType]::Button)
        $invoke = $control.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern)
        if ((Get-OrderValue $Target 'product').Current.Value -cne $ProductName -or
            (Get-OrderValue $Target 'quantity').Current.Value -cne $Quantity) { throw 'field_not_verified: row changed before submit' }
        [void](Assert-OrderScope $Target)
        $submitStarted = $true
        $invoke.Invoke()
        $deadline = [Diagnostics.Stopwatch]::StartNew()
        do {
            $receipt = Get-OrderReceipt $Target
            if ($receipt -ne $before -and $receipt -cmatch '^OK\|([0-9a-f]{32})\|' -and
                $receipt.EndsWith("|$ProductName|$Quantity", [StringComparison]::Ordinal)) {
                return @{ status = 'verified'; receiptId = $Matches[1] }
            }
            Start-Sleep -Milliseconds 80
        } while ($deadline.ElapsedMilliseconds -lt 1500)
        return @{ status = 'needs_review'; reason = 'submission receipt was not verified' }
    } catch {
        if ($submitStarted) { return @{ status = 'needs_review'; reason = 'scope or receipt was unavailable after submission' } }
        throw
    }
}

function Start-NativeOrderTarget([switch]$Ambiguous, [switch]$NoReceipt) {
    $practiceId = [guid]::NewGuid().ToString('N')
    $formScript = Join-Path $PSScriptRoot 'native_order_form.ps1'
    $arguments = @('-NoProfile', '-STA', '-File', ('"' + $formScript + '"'), '-PracticeId', $practiceId)
    if ($Ambiguous) { $arguments += '-Ambiguous' }
    if ($NoReceipt) { $arguments += '-NoReceipt' }
    $start = [Diagnostics.ProcessStartInfo]::new("$PSHOME\powershell.exe", ($arguments -join ' '))
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $process = [Diagnostics.Process]::Start($start)
    try {
        $title = "OmniAble native order practice $practiceId"
        $clock = [Diagnostics.Stopwatch]::StartNew()
        do {
            Start-Sleep -Milliseconds 100
            $process.Refresh()
            if ($process.HasExited) { throw 'practice form failed to launch' }
            if ($process.MainWindowHandle -ne [IntPtr]::Zero -and $process.MainWindowTitle -ceq $title) {
                return @{ Process = $process; Handle = $process.MainWindowHandle; Title = $title }
            }
        } while ($clock.ElapsedMilliseconds -lt 10000)
        throw 'practice form window unavailable'
    } catch {
        if (!$process.HasExited) { $process.Kill() }
        throw
    }
}
