# Interactive TASK-036 practice. Use only fictional rows.
param(
    [Parameter(Mandatory)][ValidateSet('Record', 'Replay', 'BatchRow', 'Verify', 'VerifyScope')][string]$Mode,
    [string]$TemplatePath,
    [string]$ProductName,
    [string]$Quantity
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\native_order_uia.ps1"

function Assert-Result([bool]$Passed, [string]$Description) {
    if (!$Passed) { throw "FAIL $Description" }
    Write-Host "PASS $Description"
}

function Wait-PracticeFocus($Target, [int]$Seconds = 15) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        if (![OmniPracticeDesktop]::IsDefaultInputDesktop()) { throw 'desktop_unavailable: input desktop is locked or unavailable' }
        if ([OmniPracticeDesktop]::GetAsyncKeyState(27) -lt 0) { throw 'stopped: Escape was held' }
        if ([OmniPracticeDesktop]::GetForegroundWindow() -eq $Target.Handle) { return }
        Start-Sleep -Milliseconds 100
    } while ($clock.Elapsed.TotalSeconds -lt $Seconds)
    throw 'focus_drift: approved practice form was not brought to the foreground'
}

function Select-VerifyTarget($Target) {
    # Only the automated verification activates its own synthetic fixture.
    [void](New-Object -ComObject WScript.Shell).AppActivate($Target.Title)
    $root = [Windows.Automation.AutomationElement]::FromHandle($Target.Handle)
    try { $root.SetFocus() } catch [InvalidOperationException] {}
    Wait-PracticeFocus $Target 45
}

function Invoke-Verify {
    $opened = @()
    try {
        $normal = Start-NativeOrderTarget
        $opened += $normal.Process
        Select-VerifyTarget $normal
        $before = Get-OrderReceipt $normal
        Set-OrderValue $normal 'product' 'Fictional cup'
        Set-OrderValue $normal 'quantity' '2'
        $invoke = (Find-OrderControl $normal 'submit' ([Windows.Automation.ControlType]::Button)).GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern)
        $invoke.Invoke()
        Start-Sleep -Milliseconds 250
        $template = New-NativeOrderTemplate $normal $before
        Assert-Result (($template | ConvertTo-Json -Depth 6) -notmatch 'Fictional cup|password|receiptId') 'capture produces parameter slots, excludes source values and password'
        $recordedReceipt = Get-OrderReceipt $normal
        $preview = Invoke-NativeOrderReplay $normal $template 'Fictional box' '3'
        Assert-Result ($preview.status -eq 'preview' -and $recordedReceipt -eq (Get-OrderReceipt $normal)) 'preview leaves form receipt unchanged'
        if (![OmniPracticeDesktop]::MoveWindow($normal.Handle, 70, 90, 570, 360, $true)) { throw 'failed to move synthetic window' }
        $result = Invoke-NativeOrderReplay $normal $template 'Fictional box' '3' -Approved
        Assert-Result ($result.status -eq 'verified' -and $result.receiptId) 'move and resize preserve semantic targeting and verified second row'
        try { $null = Get-OrderValue $normal 'password'; throw 'password accepted' }
        catch { if ($_.Exception.Message -notlike 'sensitive_control:*') { throw }; Write-Host 'PASS password control rejected before reading' }

        $ambiguous = Start-NativeOrderTarget -Ambiguous
        $opened += $ambiguous.Process
        Select-VerifyTarget $ambiguous
        try { $null = Invoke-NativeOrderReplay $normal $template 'Wrong window' '4' -Approved; throw 'wrong foreground accepted' }
        catch { if ($_.Exception.Message -notlike 'focus_drift:*') { throw }; Write-Host 'PASS different foreground window blocks writes' }
        try { $null = Invoke-NativeOrderReplay $ambiguous $template 'Ambiguous row' '4' -Approved; throw 'ambiguous control accepted' }
        catch { if ($_.Exception.Message -notlike 'control_missing_or_ambiguous:*') { throw }; Write-Host 'PASS ambiguous automation identifier blocks writes' }

        $noReceipt = Start-NativeOrderTarget -NoReceipt
        $opened += $noReceipt.Process
        Select-VerifyTarget $noReceipt
        $result = Invoke-NativeOrderReplay $noReceipt $template 'Unverified row' '5' -Approved
        Assert-Result ($result.status -eq 'needs_review') 'missing receipt stays pending review, no retry'
    } finally {
        foreach ($process in $opened) { if (!$process.HasExited) { $process.Kill(); $process.WaitForExit() } }
    }
}

if ($Mode -eq 'Verify') { Invoke-Verify; return }
if ($Mode -eq 'BatchRow') {
    # The runner passes a bounded ASCII/base64 payload over stdin, never a command line.
    $target = $null
    try {
        $packet = [Console]::In.ReadToEnd()
        if ($packet.Length -gt 16384) { throw 'invalid_row: oversized request' }
        $request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($packet)) | ConvertFrom-Json
        if ($request.approved -isnot [bool] -or !$request.approved) { throw 'not_approved: row approval required' }
        $target = Start-NativeOrderTarget
        $null = Invoke-NativeOrderReplay $target $request.template $request.productName $request.quantity
        [Console]::Error.WriteLine("Select the approved window: $($target.Title). Hold Escape to stop.")
        Wait-PracticeFocus $target
        $result = Invoke-NativeOrderReplay $target $request.template $request.productName $request.quantity -Approved
    } catch {
        # Replay itself traps any error after Invoke and returns needs_review.
        $result = @{ status = 'not_submitted' }
        [Console]::Error.WriteLine($_.Exception.Message)
    } finally {
        if ($target -and !$target.Process.HasExited) { $target.Process.Kill(); $target.Process.WaitForExit() }
    }
    $result | ConvertTo-Json -Compress
    return
}
if ($Mode -eq 'VerifyScope') {
    $target = Start-NativeOrderTarget
    try {
        $root = [Windows.Automation.AutomationElement]::FromHandle($target.Handle)
        Assert-Result ($root.Current.Name -ceq $target.Title -and $root.Current.ProcessId -eq $target.Process.Id -and
            $root.Current.AutomationId -ceq 'omni-native-order-v1') 'real WPF window presents approved identity'
        $empty = [Windows.Automation.Condition]::TrueCondition
        $nodes = $root.FindAll([Windows.Automation.TreeScope]::Descendants, $empty)
        foreach ($id in @('product', 'quantity', 'submit', 'receipt', 'password')) {
            Assert-Result (@($nodes | Where-Object { $_.Current.AutomationId -ceq $id }).Count -eq 1) "semantic control $id is discoverable"
        }
        $password = $nodes | Where-Object { $_.Current.AutomationId -ceq 'password' }
        Assert-Result ($password.Current.IsPassword) 'actual password control exposes exclusion metadata'
        if ([OmniPracticeDesktop]::GetForegroundWindow() -ne $target.Handle) {
            try { $null = Assert-OrderScope $target; throw 'unexpected write scope' }
            catch { if ($_.Exception.Message -notlike 'focus_drift:*' -and $_.Exception.Message -notlike 'desktop_unavailable:*') { throw }; Write-Host 'PASS background fixture refused before writes' }
        } else { Write-Host 'NOT RUN background refusal: fixture is the foreground window' }
    } finally {
        if (!$target.Process.HasExited) { $target.Process.Kill(); $target.Process.WaitForExit() }
    }
    return
}
if (!$TemplatePath) { throw 'Supply a template path outside project data.' }
$target = Start-NativeOrderTarget
try {
    if ($Mode -eq 'Record') {
        if (Test-Path -LiteralPath $TemplatePath) { throw 'Use a new template path to avoid overwriting an existing template.' }
        Write-Host 'Select the new synthetic form. Enter a fictional product and quantity, then submit within 60 seconds. Hold Escape to stop.'
        Wait-PracticeFocus $target
        $before = Get-OrderReceipt $target
        Write-Host 'Recording ready. Submit the synthetic order in the selected window.'
        $clock = [Diagnostics.Stopwatch]::StartNew()
        do {
            Start-Sleep -Milliseconds 150
            $after = Get-OrderReceipt $target
            if ($after -ne $before -and $after.StartsWith('OK|')) {
                $template = New-NativeOrderTemplate $target $before
                New-Item -ItemType File -Path $TemplatePath -Value ($template | ConvertTo-Json -Depth 6) -ErrorAction Stop | Out-Null
                Write-Host 'Saved native practice template with parameter slots.'
                return
            }
        } while ($clock.ElapsedMilliseconds -lt 60000)
        throw 'recording_incomplete: no verified submit within 60 seconds'
    }
    $template = Get-Content -LiteralPath $TemplatePath -Raw | ConvertFrom-Json
    Invoke-NativeOrderReplay $target $template $ProductName $Quantity | ConvertTo-Json
    if ((Read-Host 'Type APPROVE to fill and submit exactly the previewed row') -cne 'APPROVE') { return }
    Write-Host 'Switch to the approved synthetic form now. Hold Escape to stop.'
    Wait-PracticeFocus $target
    Invoke-NativeOrderReplay $target $template $ProductName $Quantity -Approved | ConvertTo-Json
} finally {
    if (!$target.Process.HasExited) { $target.Process.Kill(); $target.Process.WaitForExit() }
}
