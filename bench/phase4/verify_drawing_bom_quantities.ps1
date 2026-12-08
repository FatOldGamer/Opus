$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$source = Join-Path $PSScriptRoot 'inventor_drawing.ps1'
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($source, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw ($parseErrors -join "`n") }

# Load only the data-only helpers. Running the adapter would open Inventor.
$names = @('Get-DefinitionId', 'Get-NativeBomQuantitiesByDefinition', 'Test-NativeDrawingSheetValuesEqual')
$functions = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in $names
}, $false)
if ($functions.Count -ne $names.Count) { throw 'The BOM verification could not load its helpers.' }
. ([scriptblock]::Create(($functions.Extent.Text -join "`n")))

$original = [ordered]@{
    s01 = [ordered]@{ 'D:\original\base-0001.ipt' = 12; 'D:\original\bolt-0002.ipt' = 3 }
    s02 = [ordered]@{ 'D:\original\base-0001.ipt' = 1 }
}
$copy = [ordered]@{
    s02 = [ordered]@{ 'C:\isolated\parts\base-0001.ipt' = 1 }
    s01 = [ordered]@{ 'C:\isolated\parts\bolt-0002.ipt' = 3; 'C:\isolated\parts\base-0001.ipt' = 12 }
}
$before = Get-NativeBomQuantitiesByDefinition $original
$after = Get-NativeBomQuantitiesByDefinition $copy
if (-not (Test-NativeDrawingSheetValuesEqual $before $after)) {
    throw 'Relocating and reordering unchanged BOM rows and sheets caused a mismatch.'
}

$after.s01['base:0001'] = 1
$after.s02['base:0001'] = 12
if (Test-NativeDrawingSheetValuesEqual $before $after) { throw 'A change in per-sheet quantities was accepted.' }
$after.s01['base:0001'] = 12
$after.s02['base:0001'] = 1

$after.s01.Remove('bolt:0002')
if (Test-NativeDrawingSheetValuesEqual $before $after) { throw 'A missing definition was accepted.' }
$after.s01['bolt:0003'] = 3
if (Test-NativeDrawingSheetValuesEqual $before $after) { throw 'A replacement definition was accepted.' }
$after.s01.Remove('bolt:0003')
$after.s01['bolt:0002'] = 3

$after['s03'] = $after['s02']
$after.Remove('s02')
if (Test-NativeDrawingSheetValuesEqual $before $after) { throw 'A different sheet identity was accepted.' }

$duplicate = [ordered]@{
    s01 = [ordered]@{ 'D:\original\base-0001.ipt' = 2; 'C:\isolated\base-0001.ipt' = 3 }
}
$rejected = $false
try { $null = Get-NativeBomQuantitiesByDefinition $duplicate }
catch { $rejected = $true }
if (-not $rejected) { throw 'Multiple paths aliasing a single definition on one sheet were accepted.' }

$oldBalloons = [ordered]@{
    s01 = [ordered]@{ occurrence = 'Module:1:sled'; definition = 'base:0001'; item_number = '4' }
}
$newBalloons = [ordered]@{
    s01 = [ordered]@{ item_number = '4'; definition = 'base:0001'; occurrence = 'Module:1:sled' }
}
if (-not (Test-NativeDrawingSheetValuesEqual $oldBalloons $newBalloons)) {
    throw 'Reordering unchanged balloon properties caused a mismatch.'
}
$newBalloons.s01['occurrence'] = 'Module:2:sled'
if (Test-NativeDrawingSheetValuesEqual $oldBalloons $newBalloons) { throw 'A different balloon association was accepted.' }
$newBalloons.s01['occurrence'] = 'Module:1:Sled'
if (Test-NativeDrawingSheetValuesEqual $oldBalloons $newBalloons) { throw 'A change in balloon association case was accepted.' }

'Drawing BOM and balloon identity verification passed.'
