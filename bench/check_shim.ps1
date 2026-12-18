# Run in an x64 Developer PowerShell after prepare_m41_sdk.ps1. The wheel
# libraries stay unmodified. Only the shim and the C ABI tests are instrumented.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('ASan','Tidy')][string]$Mode,
    [string]$WorkerRuntime
)
$ErrorActionPreference='Stop'
$PSNativeCommandUseErrorActionPreference=$true
if (!$env:OPUS_OCCT_SDK) {throw 'Set OPUS_OCCT_SDK first'}
$sdk=(Resolve-Path -LiteralPath $env:OPUS_OCCT_SDK).Path
$root=Split-Path $PSScriptRoot -Parent
$shim=Join-Path $root 'product/kernel/occt-shim'
$sources=@("$shim/box.cpp","$shim/part.cpp","$shim/worker.cpp","$PSScriptRoot/shim_tests.cpp")
if ($Mode -eq 'Tidy') {
    # Treat external SDK headers as system headers, but include isolated.hxx
    # and the C ABI headers in the diagnostic scope via .clang-tidy.
    clang-tidy.exe --version
    $formatFiles = @(Get-ChildItem -LiteralPath $shim -File -Recurse | Select-Object -ExpandProperty FullName)
    if (!$formatFiles.Count) {throw 'No shim sources'}
    clang-format.exe --dry-run --Werror @formatFiles "$PSScriptRoot/shim_tests.cpp"
    $flags=@('-std=c++20',"-I$shim",'-isystem',"$sdk/include")
    clang-tidy.exe "--config-file=$root/.clang-tidy" @sources -- @flags
    return
}

$toolkits='TKOffset','TKFillet','TKBool','TKBO','TKPrim','TKTopAlgo','TKGeomAlgo',
    'TKBRep','TKGeomBase','TKG3d','TKG2d','TKMath','TKernel'
$libs=$toolkits | ForEach-Object {Join-Path $sdk "lib/$_.lib"}
$wheel=python -c "import sysconfig; from pathlib import Path; print(Path(sysconfig.get_paths()['purelib'])/'cadquery_ocp_novtk.libs')"
$runtime=if ($WorkerRuntime) {(Resolve-Path -LiteralPath $WorkerRuntime).Path} else {$wheel}
$dll=@(Get-ChildItem -LiteralPath $runtime -Filter 'TKernel-*.dll' -File)
if ($dll.Count -ne 1) {throw "Expected exactly one TKernel in $runtime"}
$variant=if ($WorkerRuntime) {'worker'} else {'stock'}
$temp=Join-Path ([IO.Path]::GetTempPath()) "opus-asan-$([guid]::NewGuid())"
New-Item -ItemType Directory -Path $temp | Out-Null
Write-Host "ASan build directory $temp"
Push-Location -LiteralPath $temp
try {
    Copy-Item -LiteralPath $dll[0].FullName -Destination $temp
    $compile=@('/nologo','/std:c++20','/EHsc','/MD','/fsanitize=address','/Zi','/Od',
        '/bigobj','/Fe:shim_tests.exe',"/I$shim","/I$sdk/include")
    cl.exe @compile @sources /link /INCREMENTAL:NO @libs
    if ($LASTEXITCODE -ne 0) {throw 'Could not build the shim with AddressSanitizer'}
    $imports=dumpbin.exe /dependents shim_tests.exe
    if (!($imports -match 'clang_rt\.asan_dynamic-x86_64\.dll')) {
        throw 'Missing x64 ASan runtime import'
    }
    & ./shim_tests.exe $variant
    if ($LASTEXITCODE -ne 0) {throw "ASan failed on $variant"}
} finally {
    Pop-Location
}
