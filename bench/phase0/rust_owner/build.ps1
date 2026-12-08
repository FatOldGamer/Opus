param(
    [Parameter(Mandatory=$true)][string]$Rust,
    [Parameter(Mandatory=$true)][string]$WheelSdk,
    [Parameter(Mandatory=$true)][string]$BuildRoot,
    [string]$CMake = 'cmake.exe',
    [string]$Ninja = 'ninja.exe'
)

$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $BuildRoot) { throw 'Choose a new build directory for the clean measurements.' }
$null = New-Item -ItemType Directory -Path $BuildRoot
$BuildRoot = (Resolve-Path -LiteralPath $BuildRoot).Path
$Rust = (Resolve-Path -LiteralPath $Rust).Path
$WheelSdk = (Resolve-Path -LiteralPath $WheelSdk).Path
$env:RUSTC = "$Rust\rustc\bin\rustc.exe"
$env:RUSTDOC = "$Rust\rustc\bin\rustdoc.exe"
$env:CARGO_HOME = "$BuildRoot\cargo"
$env:CARGO_TARGET_DIR = "$BuildRoot\target"
$env:OPUS_OWNER_KERNEL_DIR = "$BuildRoot\kernel"
$cargo = "$Rust\cargo\bin\cargo.exe"

function Measure-Stage([scriptblock]$Action) {
    $elapsed = [Diagnostics.Stopwatch]::StartNew()
    & $Action | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE) { throw "Build tool exited with $LASTEXITCODE" }
    return $elapsed.Elapsed.TotalMilliseconds
}

function File-Sha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $digest = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($digest.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
    finally { $digest.Dispose(); $stream.Dispose() }
}

$configure = Measure-Stage { & $CMake -S $PSScriptRoot -B $env:OPUS_OWNER_KERNEL_DIR -G Ninja `
    "-DCMAKE_MAKE_PROGRAM=$Ninja" -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release `
    "-DOPUS_OCCT_WHEEL_SDK=$WheelSdk" }
$native = Measure-Stage { & $CMake --build $env:OPUS_OWNER_KERNEL_DIR }
$rustRelease = Measure-Stage { & $cargo build --offline --locked --release --manifest-path "$PSScriptRoot\Cargo.toml" }
$null = Measure-Stage { & $cargo test --offline --locked --manifest-path "$PSScriptRoot\Cargo.toml" -p opus-owner-core }
$report = [ordered]@{
    independent_clean_builds = 1
    native_cmake_configure_ms = $configure
    native_clean_build_ms = $native
    rust_clean_release_ms = $rustRelease
    rust_version = (& $env:RUSTC --version)
    rust_dll_sha256 = File-Sha256 "$BuildRoot\target\release\opus_owner_ffi.dll"
    cpp_dll_sha256 = File-Sha256 "$BuildRoot\kernel\opus_owner_kernel.dll"
}
$report | ConvertTo-Json | Set-Content -LiteralPath "$BuildRoot\build.json" -Encoding utf8
$report | ConvertTo-Json
