param(
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$Destination
)
$ErrorActionPreference = 'Stop'
$opusPower = @"
import ctypes as c, json, threading
kernel=c.WinDLL('kernel32', use_last_error=True)
status=(c.c_ubyte*12)()
if not kernel.GetSystemPowerStatus(status): raise c.WinError(c.get_last_error())
power=c.WinDLL('powrprof', use_last_error=True)
signature=c.WINFUNCTYPE(None,c.c_int,c.c_void_p)
received=threading.Event()
modes=[]
@signature
def on_power(mode, context):
    modes.append(mode)
    received.set()
api=power.PowerRegisterForEffectivePowerModeNotifications
api.argtypes=(c.c_ulong,signature,c.c_void_p,c.POINTER(c.c_void_p))
api.restype=c.c_long
stop=power.PowerUnregisterFromEffectivePowerModeNotifications
stop.argtypes=(c.c_void_p,)
stop.restype=c.c_long
handle=c.c_void_p()
code=api(2,on_power,None,c.byref(handle))
if code==0:
    received.wait(0.5)
    stop(handle)
labels={0:'BatterySaver',1:'BetterBattery',2:'Balanced',3:'HighPerformance',4:'MaxPerformance',5:'GameMode',6:'MixedReality'}
print(json.dumps({'ac_line_status':status[0], 'effective_power_mode_api_status':code, 'effective_power_mode':labels.get(modes[-1] if modes else None), 'effective_power_mode_value':modes[-1] if modes else None}))
"@ | & $Python -B -
if ($LASTEXITCODE -ne 0) { throw 'De energiemodusmeting mislukte' }
$opusCpuBefore = @{}
Get-Process -ErrorAction SilentlyContinue | ForEach-Object { if ($null -ne $_.CPU) { $opusCpuBefore[$_.Id] = $_.CPU } }
$opusClock = [Diagnostics.Stopwatch]::StartNew()
Start-Sleep -Seconds 2
$opusCpuRows = @(Get-Process -ErrorAction SilentlyContinue | ForEach-Object {
    if ($null -ne $_.CPU -and $opusCpuBefore.ContainsKey($_.Id)) {
        $opusDelta = $_.CPU - $opusCpuBefore[$_.Id]
        if ($opusDelta -gt 0) { [pscustomobject]@{ name=$_.ProcessName; pid=$_.Id; user_and_kernel_seconds=$opusDelta } }
    }
} | Sort-Object user_and_kernel_seconds -Descending)
$opusClock.Stop()
$opusFields = @{
    captured_local=[DateTimeOffset]::Now.ToString('o')
    power=($opusPower | ConvertFrom-Json)
    active_power_scheme=((& powercfg /getactivescheme) -join " `n").Trim()
    process_cpu_sampling_seconds=$opusClock.Elapsed.TotalSeconds
    readable_process_count=$opusCpuBefore.Count
    processes_using_cpu=$opusCpuRows
}
$opusOutput = [IO.File]::Open($Destination,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::Read)
try {
    $opusWriter = [IO.StreamWriter]::new($opusOutput,[Text.UTF8Encoding]::new($false))
    try { $opusWriter.WriteLine(($opusFields | ConvertTo-Json -Depth 6)) }
    finally { $opusWriter.Dispose() }
} finally { $opusOutput.Dispose() }
