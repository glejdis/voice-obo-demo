# Creates a spoken question as a 24 kHz, 16-bit, mono WAV (the format the voice agent expects) with Windows speech
# synthesis, so voice_client.py --wav can test speech-in / speech-out without a microphone.
param(
    [Parameter(Mandatory)][string]$Text,
    [Parameter(Mandatory)][string]$Out
)

Add-Type -AssemblyName System.Speech
$format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(24000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$synth = [System.Speech.Synthesis.SpeechSynthesizer]::new()
try {
    $path = if ([IO.Path]::IsPathRooted($Out)) { $Out } else { Join-Path (Get-Location) $Out }
    $synth.SetOutputToWaveFile($path, $format)
    $synth.Speak($Text)
}
finally {
    $synth.Dispose()
}
Write-Host "Wrote $Out"
