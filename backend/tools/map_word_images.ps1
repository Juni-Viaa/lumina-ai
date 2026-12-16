param([switch]$Once, [switch]$Refresh)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
Set-Location -LiteralPath $root
$dir = Join-Path $root 'backend/media/documents'
$retryAfter = @{}
do {
    foreach ($file in Get-ChildItem -LiteralPath $dir -Filter '*.docx') {
        $layout = [IO.Path]::ChangeExtension($file.FullName, '.layout.pdf')
        $map = [IO.Path]::ChangeExtension($file.FullName, '.word-images.json')
        if (!(Test-Path -LiteralPath $layout) -or ((Test-Path -LiteralPath $map) -and !$Refresh)) { continue }
        if ($retryAfter[$file.Name] -gt [datetime]::UtcNow) { continue }
        $tempDoc = Join-Path ([IO.Path]::GetTempPath()) ("lumina-" + [guid]::NewGuid() + ".docx")
        $word = $null
        $pv = $null
        try {
            Copy-Item -LiteralPath $file.FullName -Destination $tempDoc
            # Tag a temporary copy so Word returns the original image relationship at its actual page.
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $zip = [IO.Compression.ZipFile]::Open($tempDoc, 'Update')
            try {
                $entry = $zip.GetEntry('word/document.xml')
                $xml = New-Object Xml.XmlDocument
                $xml.PreserveWhitespace = $true
                $xml.XmlResolver = $null
                $stream = $entry.Open()
                try {
                    $xml.Load($stream)
                    foreach ($inline in $xml.SelectNodes("//*[local-name()='inline']")) {
                        $props = $inline.SelectSingleNode("./*[local-name()='docPr']")
                        $pics = $inline.SelectNodes(".//*[local-name()='blip']")
                        if ($props -and $pics.Count -eq 1) {
                            $rid = $pics[0].GetAttribute('embed', 'http://schemas.openxmlformats.org/officeDocument/2006/relationships')
                            $props.SetAttribute('descr', "lumina-map-$rid")
                        }
                    }
                    $stream.SetLength(0)
                    $stream.Position = 0
                    $xml.Save($stream)
                } finally { $stream.Dispose() }
            } finally { $zip.Dispose() }
            $word = New-Object -ComObject Word.Application
            $word.AutomationSecurity = 3
            $word.Visible = $false
            $word.DisplayAlerts = 0
            try {
                $pv = $word.ProtectedViewWindows.Open($tempDoc)
            } catch {
                Copy-Item -LiteralPath $file.FullName -Destination $tempDoc -Force
                $pv = $word.ProtectedViewWindows.Open($tempDoc)
            }
            $doc = $pv.Document
            $null = $doc.ComputeStatistics(2)
            $rows = @(foreach ($shape in $doc.InlineShapes) {
                if ($shape.Type -notin 3,4) { continue }
                $range = $shape.Range.Duplicate
                $range.Collapse(1)
                $page = $range.Information(3)
                $rid = ''
                if ($shape.AlternativeText -match '^lumina-map-(rId[0-9]+)$') { $rid = $Matches[1] }
                @{page=[int]$page; relationship=$rid; width=[double]$shape.Width; height=[double]$shape.Height}

            })
            # Suppress numbering on pages with floating pictures: anchor order may differ from display order.
            $floating = @(foreach ($shape in $doc.Shapes) {
                if ($shape.Type -in 11,13) { [int]$shape.Anchor.Information(3) }
            })
            $pv.Close()
            $pv = $null
            $word.Quit()
            $word = $null
            @{rows=$rows; floating=$floating} | ConvertTo-Json -Depth 4 -Compress | docker compose exec -T backend python -m ingest.word_pages $file.Name
            if ($LASTEXITCODE -ne 0) { throw "Pemetaan gambar gagal" }
        } catch {
            Write-Warning "$($file.Name): $($_.Exception.Message)"
            $retryAfter[$file.Name] = [datetime]::UtcNow.AddMinutes(5)
        } finally {
            if ($pv) { $pv.Close() }
            if ($word) { $word.Quit() }
            if (Test-Path -LiteralPath $tempDoc) { Remove-Item -LiteralPath $tempDoc }
        }
    }
    if (!$Once) { Start-Sleep -Seconds 10 }
} while (!$Once)
