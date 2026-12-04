# Offline Windows SAPI bridge for TASK-028.
# Reads one JSON object from stdin and writes one compact JSON object to
# stdout. Audio is exchanged as base64 in memory; this script never writes
# microphone audio to disk.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

function Write-Result($value) {
    $value | ConvertTo-Json -Compress -Depth 8
}

try {
    $raw = [Console]::In.ReadToEnd()
    if ([string]::IsNullOrWhiteSpace($raw)) { throw 'empty payload' }
    $request = $raw | ConvertFrom-Json
    Add-Type -AssemblyName System.Speech

    if ($request.mode -eq 'voices') {
        $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
        $voices = @()
        foreach ($voice in $synth.GetInstalledVoices()) {
            $voices += @{
                name = $voice.VoiceInfo.Name
                culture = $voice.VoiceInfo.Culture.Name
                enabled = [bool]$voice.Enabled
            }
        }
        $synth.Dispose()
        Write-Result @{ ok = $true; engine = 'windows-sapi'; voices = $voices }
        exit 0
    }

    if ($request.mode -eq 'synthesize') {
        $text = [string]$request.text
        if ([string]::IsNullOrWhiteSpace($text)) { throw 'empty text' }
        $rate = 0
        if ($null -ne $request.rate) { $rate = [int]$request.rate }
        if ($rate -lt -10) { $rate = -10 }
        if ($rate -gt 10) { $rate = 10 }

        $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
        if ($request.voice) {
            $synth.SelectVoice([string]$request.voice)
        } elseif ($request.locale) {
            $wanted = [string]$request.locale
            $match = $synth.GetInstalledVoices() | Where-Object {
                $_.Enabled -and $_.VoiceInfo.Culture.Name -ieq $wanted
            } | Select-Object -First 1
            if ($null -ne $match) { $synth.SelectVoice($match.VoiceInfo.Name) }
        }
        $synth.Rate = $rate
        $stream = New-Object System.IO.MemoryStream
        $synth.SetOutputToWaveStream($stream)
        $synth.Speak($text)
        $bytes = $stream.ToArray()
        $voice = $synth.Voice.Name
        $synth.Dispose()
        $stream.Dispose()
        Write-Result @{
            ok = $true
            engine = 'windows-sapi'
            mime = 'audio/wav'
            audio_base64 = [Convert]::ToBase64String($bytes)
            bytes = $bytes.Length
            voice = $voice
            rate = $rate
        }
        exit 0
    }

    if ($request.mode -eq 'recognize') {
        if (-not $request.audio_base64) { throw 'missing audio' }
        $bytes = [Convert]::FromBase64String([string]$request.audio_base64)
        if ($bytes.Length -lt 44) { throw 'audio too short' }
        if (-not ([System.Text.Encoding]::ASCII.GetString($bytes, 0, 4) -eq 'RIFF')) {
            throw 'audio must be RIFF/WAVE'
        }
        $locale = 'zh-CN'
        if ($request.locale) { $locale = [string]$request.locale }
        $culture = [System.Globalization.CultureInfo]::GetCultureInfo($locale)
        $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($culture)
        $engine.MaxAlternates = 5
        $phrases = @($request.phrases | Where-Object { $_ -and ([string]$_).Trim() } | ForEach-Object { ([string]$_).Trim() })
        if ($phrases.Count -gt 0) {
            $choices = New-Object System.Speech.Recognition.Choices
            foreach ($phrase in $phrases) { $choices.Add($phrase) }
            $builder = New-Object System.Speech.Recognition.GrammarBuilder
            $builder.Culture = $culture
            $builder.Append($choices)
            $grammar = New-Object System.Speech.Recognition.Grammar($builder)
            $engine.LoadGrammar($grammar)
        } else {
            $dictation = New-Object System.Speech.Recognition.DictationGrammar
            $engine.LoadGrammar($dictation)
        }
        $stream = New-Object System.IO.MemoryStream(,$bytes)
        $engine.SetInputToWaveStream($stream)
        $result = $engine.Recognize()
        $text = ''
        $confidence = 0.0
        $alternatives = @()
        if ($null -ne $result) {
            $text = [string]$result.Text
            $confidence = [double]$result.Confidence
            foreach ($item in $result.Alternates) {
                $alternatives += @{ text = [string]$item.Text; confidence = [double]$item.Confidence }
            }
            if ($alternatives.Count -eq 0) {
                $alternatives = @(@{ text = $text; confidence = $confidence })
            }
        }
        $engine.Dispose()
        $stream.Dispose()
        Write-Result @{
            ok = $true
            engine = 'windows-sapi'
            locale = $locale
            text = $text
            confidence = $confidence
            alternatives = $alternatives
            grammar = if ($phrases.Count -gt 0) { 'choices' } else { 'dictation' }
        }
        exit 0
    }

    throw ('unknown mode: ' + [string]$request.mode)
}
catch {
    Write-Result @{ ok = $false; engine = 'windows-sapi'; error = $_.Exception.Message }
    exit 0
}