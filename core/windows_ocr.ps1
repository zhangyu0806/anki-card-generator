# Read only locally rendered images. Paths are data, never commands.
param([string]$Language, [string]$ImagePath, [switch]$Batch, [switch]$LineBounds)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Read-Operation($operation, [Type]$resultType) {
    $task = $asTask.MakeGenericMethod($resultType).Invoke($null, @($operation))
    $task.GetAwaiter().GetResult()
}
$null = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]

$languages = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
if (!$ImagePath -and !$Batch) {
    foreach ($item in $languages) { [Console]::WriteLine($item.LanguageTag) }
    exit 0
}

$selected = $languages | Where-Object { $_.LanguageTag -eq $Language } | Select-Object -First 1
if (!$selected) { exit 20 }
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($selected)
if (!$engine) { exit 20 }
function Read-Image([string]$Path) {
    $file = Read-Operation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
    $stream = Read-Operation ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    try {
        $decoder = Read-Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Read-Operation ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        try {
            $result = Read-Operation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            # Integer millidegrees avoid locale-dependent decimal separators.
            if ($LineBounds -and $result.TextAngle) {
                "Angle=$([int]($result.TextAngle * 1000))"
            }
            foreach ($line in $result.Lines) {
                if (!$LineBounds) {
                    $line.Text
                    continue
                }
                # Keep the engine's text. Bounds locate fragments and possible underlines.
                $left = $top = [int]::MaxValue
                $right = $bottom = 0
                $gap = $count = 0
                foreach ($word in $line.Words) {
                    $box = $word.BoundingRect
                    if ($count -and $box.X - $right -gt $gap) {
                        $start = $right
                        $stop = [int]$box.X
                        $gap = $stop - $start
                        $split = $count
                    }
                    $count++
                    if ($box.X -lt $left) { $left = [int]$box.X }
                    if ($box.Y -lt $top) { $top = [int]$box.Y }
                    if ($box.Right -gt $right) { $right = [int]$box.Right }
                    if ($box.Bottom -gt $bottom) { $bottom = [int]$box.Bottom }
                }
                $bounds = "$left,$top,$right,$bottom"
                # Only mark an internal gap if the original text can be split without changing any words.
                if ($gap -gt 1.1 * ($bottom - $top)) {
                    $words = $line.Text.Split(' ')
                    if ($words.Count -eq $count -and ($line.Words.Text -join ' ') -ceq $line.Text) {
                        $bounds += ",$start,$stop,$split"
                    }
                }
                "$bounds`t$($line.Text)"
            }
        } finally { $bitmap.Dispose() }
    } finally { $stream.Dispose() }
}
if (!$Batch) {
    Read-Image $ImagePath
    exit 0
}
# One response line per image, including empty and multiline results. EOF ends this batch.
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
while ($null -ne ($image = [Console]::ReadLine())) {
    $text = (Read-Image $image) -join [Environment]::NewLine
    [Console]::WriteLine([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($text)))
}
