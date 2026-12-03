# End-to-end Record/Replay regression for the synthetic form. Requires a Windows interactive desktop.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\native_order_uia.ps1"
$scriptPath = Join-Path $PSScriptRoot 'native_order_practice.ps1'
$templatePath = Join-Path ([IO.Path]::GetTempPath()) ('native-cli-' + [guid]::NewGuid().ToString('N') + '.json')
$children = [Collections.Generic.List[Diagnostics.Process]]::new()

function Start-PracticeCli([string]$Mode) {
    $arguments = '-NoProfile -STA -File "' + $scriptPath + '" -Mode ' + $Mode + ' -TemplatePath "' + $templatePath + '"'
    if ($Mode -eq 'Replay') { $arguments += ' -ProductName "Synthetic box" -Quantity 3' }
    $info = [Diagnostics.ProcessStartInfo]::new("$PSHOME\powershell.exe", $arguments)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $cli = [Diagnostics.Process]::Start($info)
    $children.Add($cli)
    return @{ Process = $cli; Err = $cli.StandardError.ReadToEndAsync() }
}

function Read-PracticeCliUntil($Cli, [string]$LastLinePattern) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $lines = @()
    do {
        $reader = $Cli.Process.StandardOutput.ReadLineAsync()
        if (!$reader.Wait([Math]::Max(1, 8000 - $clock.ElapsedMilliseconds))) { throw 'CLI output timed out.' }
        $line = $reader.Result
        if ($null -eq $line) { throw "CLI exited before expected output: $($Cli.Err.Result)" }
        $lines += $line
        if ($line -cmatch $LastLinePattern) { return ($lines -join "`n") }
    } while ($clock.ElapsedMilliseconds -lt 8000)
    throw 'CLI output timed out.'
}

function Find-PracticeCliWindow($Cli) {
    $parent = $Cli.Process
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        if ($parent.HasExited) { throw "CLI exited early: $($Cli.Err.Result)" }
        foreach ($child in (Get-CimInstance Win32_Process -Filter "ParentProcessId=$($parent.Id) AND Name='powershell.exe'")) {
            $process = Get-Process -Id $child.ProcessId -ErrorAction SilentlyContinue
            if ($process -and $process.MainWindowHandle -ne [IntPtr]::Zero -and
                $process.MainWindowTitle -cmatch '^OmniAble native order practice [a-f0-9]{32}$') {
                $children.Add($process)
                return @{ Process = $process; Handle = $process.MainWindowHandle; Title = $process.MainWindowTitle }
            }
        }
        Start-Sleep -Milliseconds 150
    } while ($clock.Elapsed.TotalSeconds -lt 10)
    throw 'No owned synthetic window appeared.'
}

function Focus-PracticeCliWindow($Target) {
    if ([OmniPracticeDesktop]::GetForegroundWindow() -ne $Target.Handle) {
        [void](New-Object -ComObject WScript.Shell).AppActivate($Target.Title)
        $root = [Windows.Automation.AutomationElement]::FromHandle($Target.Handle)
        try { $root.SetFocus() } catch [InvalidOperationException] {}
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ([OmniPracticeDesktop]::GetForegroundWindow() -ne $Target.Handle) {
        if ($clock.Elapsed.TotalSeconds -gt 5) { throw 'Owned synthetic window could not be focused.' }
        Start-Sleep -Milliseconds 100
    }
}

function Finish-PracticeCli($Cli) {
    $output = $Cli.Process.StandardOutput.ReadToEndAsync()
    if (!$Cli.Process.WaitForExit(12000)) { throw 'CLI did not finish.' }
    if ($Cli.Process.ExitCode) { throw "CLI failed: $($Cli.Err.Result)" }
    return $output.Result
}

function Assert-PracticePreview($Cli, $Target) {
    $preview = Read-PracticeCliUntil $Cli '^}$' | ConvertFrom-Json
    if ($preview.status -cne 'preview' -or $preview.target -cne $Target.Title -or $preview.productName -cne 'Synthetic box' -or
        $preview.quantity -ne '3' -or (Get-OrderReceipt $Target) -ne 'Waiting') { throw 'Replay did not preview the expected row without submission.' }
}

try {
    $record = Start-PracticeCli 'Record'
    $original = Find-PracticeCliWindow $record
    Focus-PracticeCliWindow $original
    $null = Read-PracticeCliUntil $record '^Recording ready\.'
    Set-OrderValue $original 'product' 'Synthetic cup'
    Set-OrderValue $original 'quantity' '2'
    $control = Find-OrderControl $original 'submit' ([Windows.Automation.ControlType]::Button)
    [void](Assert-OrderScope $original)
    $control.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
    $recorded = Finish-PracticeCli $record
    $saved = Get-Content -LiteralPath $templatePath -Raw
    $template = $saved | ConvertFrom-Json
    if ($recorded -notmatch 'Saved native practice template' -or $saved -match 'Synthetic cup|password|receiptId' -or
        $template.steps[0].slot -cne 'productName' -or $template.steps[1].slot -cne 'quantity') { throw 'Record output or template invalid.' }
    Write-Host 'PASS Record CLI wrote a readable template with slots and no source value'

    $decline = Start-PracticeCli 'Replay'
    $declinedTarget = Find-PracticeCliWindow $decline
    Focus-PracticeCliWindow $declinedTarget
    Assert-PracticePreview $decline $declinedTarget
    $decline.Process.StandardInput.WriteLine('DECLINE')
    $decline.Process.StandardInput.Close()
    $declined = Finish-PracticeCli $decline
    if ($declined -match '"status"\s*:') { throw 'Declined replay produced an execution result.' }
    Write-Host 'PASS Replay CLI preview did not write a receipt, and DECLINE completed without execution'

    $replay = Start-PracticeCli 'Replay'
    $newTarget = Find-PracticeCliWindow $replay
    Focus-PracticeCliWindow $newTarget
    Assert-PracticePreview $replay $newTarget
    $replay.Process.StandardInput.WriteLine('APPROVE')
    $replay.Process.StandardInput.Close()
    $replayed = Finish-PracticeCli $replay
    if ($replayed -notmatch '"status"\s*:\s*"verified"' -or $replayed -notmatch '"receiptId"\s*:\s*"[a-f0-9]{32}"') {
        throw "Replay did not verify expected new row: $replayed"
    }
    Write-Host 'PASS Replay CLI loaded saved template in a separate process and verified the previewed second row'
} finally {
    for ($i = $children.Count - 1; $i -ge 0; $i--) {
        $child = $children[$i]
        if (!$child.HasExited) { $child.Kill(); $child.WaitForExit() }
        $child.Dispose()
    }
    Remove-Item -LiteralPath $templatePath -ErrorAction SilentlyContinue
}
