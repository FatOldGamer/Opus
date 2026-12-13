# Windows x64 release build (ADR-009). Run after prepare_m41_sdk.ps1 in the VS developer shell.
[CmdletBinding()]
param([string]$Source, [string]$Runtime, [switch]$WorkerAllocator)
$ErrorActionPreference='Stop'
$PSNativeCommandUseErrorActionPreference=$true
if (!$env:OPUS_OCCT_SDK) {throw 'Set OPUS_OCCT_SDK first'}
if ($WorkerAllocator -and !$Source) {
    $base=Split-Path $env:OPUS_OCCT_SDK -Parent
    $Source=Join-Path $base 'OCCT-8_0_1'
    if (!(Test-Path -LiteralPath $Source)) {$Source=Join-Path $base 'occt-source/OCCT-8_0_1'}
}
if (!$Runtime) {
    $Runtime=python -c "from pathlib import Path; import sysconfig; print(Path(sysconfig.get_paths()['purelib'])/'cadquery_ocp_novtk.libs')"
}
$target=if ($env:CARGO_TARGET_DIR) {[IO.Path]::GetFullPath($env:CARGO_TARGET_DIR)} else {Join-Path $PSScriptRoot 'target'}
$stage=$Runtime
if ($WorkerAllocator) {
    $stage=Join-Path $target 'opus-native'
    & "$PSScriptRoot/kernel/build-worker.ps1" -Source $Source -Destination $stage -Runtime $Runtime
}
$dll=@(Get-ChildItem -LiteralPath $stage -Filter 'TKernel-*.dll' -File)
if ($dll.Count -ne 1) {throw "Expected exactly one TKernel in $stage"}
$digest=(Get-FileHash -LiteralPath $dll[0].FullName).Hash
cargo build --manifest-path "$PSScriptRoot/Cargo.toml" --workspace --release --bins --examples --locked
# Windows looks beside the executable before PATH. Explicitly restore the
# original wheel DLL when switching a previously patched target back to stock.
foreach ($subdir in 'release','release/examples','release/deps') {
    $folder=Join-Path $target $subdir
    $stale=Get-ChildItem -LiteralPath $folder -Filter 'TKernel-*.dll' -File |
        Where-Object Name -ne $dll[0].Name
    if ($stale) {throw "Unexpected TKernel in $folder. Use a fresh target after changing SDK."}
    Copy-Item -LiteralPath $dll[0].FullName -Destination $folder
    if ((Get-FileHash -LiteralPath (Join-Path $folder $dll[0].Name)).Hash -ne $digest) {
        throw "TKernel deployment mismatch in $folder"
    }
}
$env:PATH="$Runtime;$env:PATH"
$smokeArgs=@('--smoke')
if ($WorkerAllocator) {$smokeArgs+='--require-local'}
$smoke=& "$target/release/examples/opus-worker-check.exe" @smokeArgs
if ($LASTEXITCODE -ne 0) {throw 'TKernel smoke test failed'}
$state=$smoke | ConvertFrom-Json
if ($null -eq $state.after.created -or (($state.after.created -gt 0) -ne $WorkerAllocator.IsPresent)) {
    throw 'Loaded TKernel does not match the requested allocator'
}
Write-Host "TKernel $($dll[0].Name) SHA256 $digest worker allocator $($WorkerAllocator.IsPresent)"
$smoke
