# App-local OCCT foundation. The SDK, wheel and upstream sources stay read-only.
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Source,
      [Parameter(Mandatory)][string]$Destination,
      [Parameter(Mandatory)][string]$Runtime)
$ErrorActionPreference='Stop'
$PSNativeCommandUseErrorActionPreference=$true
$src=(Resolve-Path -LiteralPath $Source).Path
$out=(New-Item -ItemType Directory -Force -Path $Destination).FullName
$cpp=Join-Path $src 'src\FoundationClasses\TKernel\NCollection\NCollection_BaseAllocator.cxx'
if ((Get-FileHash -LiteralPath $cpp).Hash -ne '413466CEAC2F98B21660FAF91262EE723BC1C8D936C3AD40D643CD9FC6985DB7') {
    throw 'Expected the original OCCT 8.0.1 NCollection_BaseAllocator.cxx'
}
$tk=@(Get-ChildItem -LiteralPath $Runtime -Filter 'TKernel-*.dll' -File)
if ($tk.Count -ne 1) {throw 'Expected one TKernel DLL from the OCCT 8.0.1 wheel'}
$modules=@('FoundationClasses=ON','ModelingData=OFF','ModelingAlgorithms=OFF','Visualization=OFF','ApplicationFramework=OFF','DataExchange=OFF','Draw=OFF') | ForEach-Object {"-DBUILD_MODULE_$_"}
cmake -S $src -B $out -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release -DCMAKE_EXPORT_NO_PACKAGE_REGISTRY=ON -DINSTALL_DIR_INCLUDE=include @modules -DUSE_FREETYPE=OFF -DUSE_TBB=OFF -DUSE_OPENGL=OFF -DUSE_VTK=OFF -DBUILD_ENABLE_COTIRE=OFF
function Write-OpusSource([string]$Path,[string]$Text) {
    if (!(Test-Path -LiteralPath $Path) -or [IO.File]::ReadAllText($Path) -cne $Text) {
        [IO.File]::WriteAllText($Path,$Text)
    }
}
$original=[IO.File]::ReadAllText($cpp)
$pos=$original.IndexOf('const occ::handle<NCollection_BaseAllocator>& NCollection_BaseAllocator::CommonBaseAllocator()')
$open=$original.IndexOf('{',$pos)
if ($pos -lt 0 -or $open -lt 0) {throw 'Expected CommonBaseAllocator()'}
$extra=[IO.File]::ReadAllText("$PSScriptRoot/occt-shim/worker_allocator.inc")
$lf=[char]10
$body=$original.Insert($open+1,"$lf  if (localOwner) return *localOwner;").Insert($pos,$extra+$lf)
Write-OpusSource "$out/opus_allocator.cxx" $body
Write-OpusSource "$out/worker.h" ([IO.File]::ReadAllText("$PSScriptRoot/occt-shim/worker.h"))
# Substitute just this translation unit and use a separate object file.
$rules=[IO.File]::ReadAllText("$out/build.ninja")
$key=$cpp.Replace(':','$:').Replace(' ','$ ')
if (!$rules.Contains($key) -or !$rules.Contains('NCollection_BaseAllocator.cxx.obj')) {
    throw 'Unexpected OCCT Ninja source rule'
}
Write-OpusSource "$out/opus.ninja" ($rules.Replace($key,'opus_allocator.cxx').Replace('NCollection_BaseAllocator.cxx.obj','opus_allocator.cxx.obj'))
ninja -C $out -f opus.ninja -j 6 TKernel
$compiled=@(Get-ChildItem "$out/win64" -Filter TKernel.dll -Recurse -File)
if ($compiled.Count -ne 1) {throw 'Expected one locally built foundation'}
Copy-Item -LiteralPath $compiled[0].FullName -Destination (Join-Path $out $tk[0].Name)
