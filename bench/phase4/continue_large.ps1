[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$MetricIdwTemplate,
    [string]$RunDirectory = 'phase4/large-series'
)

# Resume the native fixture on the existing Inventor desktop session.
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo
$windowShell = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$python = Join-Path $repo '.venv/Scripts/python.exe'
$template = (Resolve-Path -LiteralPath $MetricIdwTemplate).Path
$fixtures = Join-Path $PSScriptRoot 'live-fixtures'
$large = Join-Path $fixtures 'assembly-large'
$partReceiptPath = Join-Path $fixtures 'assembly-large-parts-complete.json'
$progress = Join-Path $fixtures 'assembly-large-progress.log'
$out = [IO.Path]::GetFullPath($RunDirectory)
if (Test-Path -LiteralPath $out) { throw 'Gebruik een nieuwe uitvoermap voor deze vervolgtaak.' }
[void](New-Item -ItemType Directory -Path $out)

function Write-Stage([string]$Name, [string]$Status, [int]$Code = 0) {
    $entry = [ordered]@{ utc = [DateTime]::UtcNow.ToString('o'); stage = $Name; status = $Status; exit_code = $Code }
    $line = $entry | ConvertTo-Json -Compress
    [IO.File]::AppendAllText((Join-Path $out 'stages.jsonl'), $line + "`n", [Text.UTF8Encoding]::new($false))
    Write-Output $line
}

function Invoke-Stage([string]$Name, [string]$Executable, [string[]]$Arguments) {
    Write-Stage $Name 'running' | Out-Host
    & $Executable @Arguments | Out-Host
    $code = $LASTEXITCODE
    $state = if ($code -eq 0) { 'completed' } else { 'failed' }
    Write-Stage $Name $state $code | Out-Host
    return $code
}

Write-Stage 'parts' 'waiting'
while (-not (Test-Path -LiteralPath $partReceiptPath -PathType Leaf)) {
    $last = Get-Content -LiteralPath $progress -Tail 1
    if ($last -match 'Failure at line') {
        Write-Stage 'parts' 'failed' 2
        throw $last
    }
    Start-Sleep -Seconds 20
}
$partReceipt = Get-Content -LiteralPath $partReceiptPath -Raw | ConvertFrom-Json
if ($partReceipt.build.status -ne 'staged' -or $partReceipt.build.through -ne 'parts' -or
    $partReceipt.build.native_part_definitions -ne 5000) {
    throw 'Het afgesloten onderdelenstadium bewijst de 5.000 native definities niet.'
}
Write-Stage 'parts' 'completed'

$assemblyAdapter = Join-Path $PSScriptRoot 'inventor_assembly.ps1'
$drawingController = Join-Path $PSScriptRoot 'continue_drawing.ps1'
$drawingArguments = @('-NoProfile', '-NonInteractive', '-Sta', '-File', $drawingController,
                      '-MetricIdwTemplate', $template, '-RunDirectory', (Join-Path $out 'drawing'))
$pilot = Invoke-Stage 'drawing_pilot' $windowShell ($drawingArguments + @('-Through', 'pilot'))

$stage = 0
do {
    $stage++
    $name = 'assembly-build-{0:000}' -f $stage
    $receiptPath = Join-Path $out "$name.json"
    $fixture = Invoke-Stage $name $windowShell @(
        '-NoProfile', '-Sta', '-File', $assemblyAdapter, '-Action', 'build', '-Size', 'large',
        '-Fixture', $large, '-ResumeBuild', '-BuildThrough', 'top', '-NativeCleanupEvery', '8',
        '-TopBatchSize', '150', '-TopCheckpointEvery', '500', '-MaxNativeWrites', '500',
        '-ReportFile', $receiptPath, '-ProgressLog', $progress
    )
    if ($fixture -ne 0) { exit $fixture }
    $build = (Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json).build
    if ($build.status -eq 'paused' -and $build.native_writes -le 0) {
        throw 'De native bouwstap is gepauzeerd zonder voortgang.'
    }
} while ($build.status -eq 'paused')
$nativeAssembly = Join-Path $large 'assembly.iam'
if (-not $build.top_sha256 -or (Get-FileHash -LiteralPath $nativeAssembly -Algorithm SHA256).Hash -cne $build.top_sha256) {
    throw 'De opgeleverde native hoofdsamenstelling komt niet overeen met het bouwbewijs.'
}

$assembly = Invoke-Stage 'assembly_pairs' $python @(
    '-u', '-m', 'phase4.paired_native', '--task', 'assembly-50k-first-exact-edit',
    '--fixture', $large, '--output', (Join-Path $out 'assembly'), '--trials', '60'
)
if ($pilot -ne 0) {
    Write-Stage 'drawing_pairs' 'blocked_by_pilot' 2
    exit 2
}

$drawing = Invoke-Stage 'drawing_pairs' $windowShell $drawingArguments
if ($assembly -ne 0 -or $drawing -ne 0) { exit 2 }
