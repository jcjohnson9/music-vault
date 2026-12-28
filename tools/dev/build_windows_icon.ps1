# Repackage the original, unmodified PNG as a multi-resolution Windows icon.
# Run manually after changing the source artwork; no external tools required.
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing
$folder = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..\assets\icons")).Path
$source = [Drawing.Bitmap]::FromFile((Join-Path $folder "music_vault_icon.png"))
$output = Join-Path $folder "music_vault.ico"
$frames = @()
try {
    if ($source.Width -ne 1024 -or $source.Height -ne 1024) {
        throw "Recheck the logo bounds before packaging a different PNG."
    }
    # The logo spans x=116..901, y=107..900 in the master. Keep the rounded
    # corners, with an even safe area on all four sides of the Windows cell.
    $bounds = [Drawing.Rectangle]::new(99, 94, 820, 820)
    foreach ($size in @(16, 20, 24, 32, 40, 48, 64, 96, 128, 256)) {
        $bitmap = [Drawing.Bitmap]::new($size, $size, [Drawing.Imaging.PixelFormat]::Format32bppArgb)
        $graphics = [Drawing.Graphics]::FromImage($bitmap)
        $frame = [IO.MemoryStream]::new()
        try {
            $graphics.CompositingMode = [Drawing.Drawing2D.CompositingMode]::SourceCopy
            $graphics.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $graphics.PixelOffsetMode = [Drawing.Drawing2D.PixelOffsetMode]::HighQuality
            $graphics.DrawImage($source, [Drawing.Rectangle]::new(0, 0, $size, $size), $bounds, [Drawing.GraphicsUnit]::Pixel)
            $bitmap.Save($frame, [Drawing.Imaging.ImageFormat]::Png)
            $frames += [pscustomobject]@{Size = $size; Bytes = $frame.ToArray()}
        } finally {
            $frame.Dispose()
            $graphics.Dispose()
            $bitmap.Dispose()
        }
    }
} finally {
    $source.Dispose()
}

$image = [IO.MemoryStream]::new()
$writer = [IO.BinaryWriter]::new($image)
try {
    $writer.Write([uint16]0)
    $writer.Write([uint16]1)
    $writer.Write([uint16]$frames.Count)
    $offset = 6 + 16 * $frames.Count
    foreach ($frame in $frames) {
        $side = [byte]($frame.Size % 256)
        $writer.Write([byte[]]@($side, $side, 0, 0))
        $writer.Write([uint16]1)
        $writer.Write([uint16]32)
        $writer.Write([uint32]$frame.Bytes.Length)
        $writer.Write([uint32]$offset)
        $offset += $frame.Bytes.Length
    }
    foreach ($frame in $frames) { $writer.Write([byte[]]$frame.Bytes) }
    $writer.Flush()
    [IO.File]::WriteAllBytes($output, $image.ToArray())
    Write-Output "Packaged $($frames.Count) Windows icon sizes."
} finally {
    $writer.Dispose()
    $image.Dispose()
}
