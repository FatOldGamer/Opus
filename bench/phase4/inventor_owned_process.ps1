function Initialize-OwnedInventorWindowsApi {
    if ('OpusInventor.OwnedProcessWindow' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;
namespace OpusInventor
{
    public static class OwnedProcessWindow
    {
        [DllImport("user32.dll", SetLastError = true)]
        private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
        [DllImport("advapi32.dll", SetLastError = true)]
        private static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);

        public static int ProcessId(IntPtr window)
        {
            uint pid;
            if (GetWindowThreadProcessId(window, out pid) == 0) return 0;
            return checked((int)pid);
        }

        public static string OwnerSid(int pid)
        {
            IntPtr process = OpenProcess(0x1000, false, pid);
            if (process == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
            try
            {
                IntPtr token;
                if (!OpenProcessToken(process, 0x0008, out token))
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                try
                {
                    using (var identity = new WindowsIdentity(token))
                        return identity.User.Value;
                }
                finally { CloseHandle(token); }
            }
            finally { CloseHandle(process); }
        }
    }
}
'@
}

function Assert-OwnedInventorSta {
    if (-not [Environment]::Is64BitProcess -or
        [Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
        throw 'Een eigen Inventor-proces vereist een 64-bits STA op het Windows-bureaublad.'
    }
}

function Get-OwnedInventorWindowPid([IntPtr] $Window) {
    Initialize-OwnedInventorWindowsApi
    return [OpusInventor.OwnedProcessWindow]::ProcessId($Window)
}

function Assert-OwnedInventorExecutable([type] $ComType, [string] $ExpectedPath) {
    $class = $ComType.GUID.ToString('B')
    $key = Get-Item -LiteralPath "Registry::HKEY_CLASSES_ROOT\CLSID\$class\LocalServer32" -ErrorAction Stop
    try { $command = $key.GetValue('') }
    finally { $key.Close() }
    if ($command -notmatch '^\s*"?(?<path>[^"]+?\.exe)"?(?:\s|$)') {
        throw 'De geregistreerde Inventor COM-server verwijst niet naar een herkenbaar uitvoerbaar bestand.'
    }
    $registeredPath = [IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables($Matches.path))
    if ($registeredPath -ine $ExpectedPath) {
        throw 'De geregistreerde Inventor COM-server wijkt af van het verwachte uitvoerbare bestand.'
    }
}

function Assert-OwnedInventorProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Owned,
        [object] $Application = $Owned.App,
        [switch] $RequireEmpty
    )
    Assert-OwnedInventorSta
    if ($Owned.PSObject.TypeNames[0] -cne 'Opus.InventorOwnedProcess' -or
        $null -eq $Application -or
        -not [object]::ReferenceEquals($Application.PSObject.BaseObject, $Owned.App.PSObject.BaseObject)) {
        throw 'De proef gebruikt niet hetzelfde Inventor-object dat de eigen sessie heeft gestart.'
    }
    $window = [IntPtr][long]$Application.MainFrameHWND
    if ($window -eq [IntPtr]::Zero -or $window -ne $Owned.Hwnd -or
        (Get-OwnedInventorWindowPid $window) -ne $Owned.Pid) {
        throw 'Het COM-object verwijst niet meer naar het geregistreerde proefvenster.'
    }
    $process = [Diagnostics.Process]::GetProcessById($Owned.Pid)
    try {
        if ($process.SessionId -ne $Owned.SessionId -or
            $process.StartTime.ToUniversalTime().Ticks -ne $Owned.StartTimeUtc.Ticks -or
            [OpusInventor.OwnedProcessWindow]::OwnerSid($Owned.Pid) -cne $Owned.OwnerSid -or
            $process.MainModule.FileName -ine $Owned.Path -or
            $process.MainModule.FileVersionInfo.FileVersion -cne $Owned.ImageVersion) {
            throw 'Het geregistreerde Inventor-proces, de Windows-sessie of het productimage is gewijzigd.'
        }
    } finally { $process.Dispose() }
    if ($RequireEmpty -and $Application.Documents.Count -ne 0) {
        throw 'De eigen Inventor-sessie bevat geopende documenten.'
    }
}

function Close-OwnedInventorProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)] $Owned,
        [ValidateRange(1, 600)] [int] $TimeoutSeconds = 120
    )
    Assert-OwnedInventorSta
    if ($Owned.PSObject.TypeNames[0] -cne 'Opus.InventorOwnedProcess') {
        throw 'Een sluitverzoek vereist een eigen Inventor-procesbewijs.'
    }
    $process = $Owned.Process
    $alreadyExited = $process.HasExited
    $quitError = $null
    $timer = [Diagnostics.Stopwatch]::StartNew()
    if (-not $alreadyExited) {
        Assert-OwnedInventorProcess -Owned $Owned -Application $Owned.App -RequireEmpty
        try { $Owned.App.Quit() }
        catch [Runtime.InteropServices.COMException] { $quitError = $_.Exception.Message }
    }
    $remainingMs = [int][Math]::Max(0, $TimeoutSeconds * 1000 - $timer.ElapsedMilliseconds)
    $exited = $process.WaitForExit($remainingMs)
    $code = $null
    if ($exited) {
        try { $code = $process.ExitCode }
        catch [InvalidOperationException] { }
    }
    return [pscustomobject]@{
        Pid = $Owned.Pid
        StartTimeUtc = $Owned.StartTimeUtc.ToString('o')
        AlreadyExited = $alreadyExited
        ExitConfirmed = $exited
        ExitCode = $code
        QuitError = $quitError
        DurationMs = $timer.Elapsed.TotalMilliseconds
    }
}

function New-OwnedInventorProcess {
    [CmdletBinding()]
    param(
        [string] $Executable = 'C:\Program Files\Autodesk\Inventor 2026\Bin\Inventor.exe',
        [ValidateRange(1, 600)] [int] $ReadyTimeoutSeconds = 120,
        [int[]] $ProtectedProcessId = @()
    )
    Assert-OwnedInventorSta
    Initialize-OwnedInventorWindowsApi
    $expectedImage = Get-Item -LiteralPath $Executable -ErrorAction Stop
    if ($expectedImage.PSIsContainer -or $expectedImage.Name -ine 'Inventor.exe' -or
        -not $expectedImage.VersionInfo.FileVersion) {
        throw 'Het verwachte Inventor-image ontbreekt of heeft geen versiegegevens.'
    }
    $comType = [type]::GetTypeFromProgID('Inventor.Application', $true)
    Assert-OwnedInventorExecutable $comType $expectedImage.FullName

    $before = [Collections.Generic.HashSet[int]]::new()
    foreach ($id in $ProtectedProcessId) { [void]$before.Add($id) }
    foreach ($process in [Diagnostics.Process]::GetProcessesByName('Inventor')) {
        try { [void]$before.Add($process.Id) }
        finally { $process.Dispose() }
    }
    $caller = [Diagnostics.Process]::GetCurrentProcess()
    try {
        $session = $caller.SessionId
        $ownerSid = [OpusInventor.OwnedProcessWindow]::OwnerSid($caller.Id)
    }
    finally { $caller.Dispose() }

    $createdAfter = [DateTime]::UtcNow
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $app = [Activator]::CreateInstance($comType)
    $owned = $null
    $window = [IntPtr]::Zero
    try {
        do {
            try { $window = [IntPtr][long]$app.MainFrameHWND }
            catch [Runtime.InteropServices.COMException] { $window = [IntPtr]::Zero }
            if ($window -ne [IntPtr]::Zero) { break }
            Start-Sleep -Milliseconds 100
        } while ($timer.Elapsed.TotalSeconds -lt $ReadyTimeoutSeconds)

        $pidFound = Get-OwnedInventorWindowPid $window
        if ($pidFound -le 0 -or $before.Contains($pidFound)) {
            throw 'COM gaf geen aantoonbaar nieuw Inventor-proces terug. De sessie is niet gewijzigd.'
        }
        $process = [Diagnostics.Process]::GetProcessById($pidFound)
        try {
            $start = $process.StartTime.ToUniversalTime()
            $image = $process.MainModule
            if ($start -lt $createdAfter -or $process.SessionId -ne $session -or
                [OpusInventor.OwnedProcessWindow]::OwnerSid($pidFound) -cne $ownerSid -or
                $image.FileName -ine $expectedImage.FullName -or
                $image.FileVersionInfo.FileVersion -cne $expectedImage.VersionInfo.FileVersion) {
                throw 'Het teruggegeven Inventor-proces voldoet niet aan het bewijs van een eigen sessie.'
            }
            $owned = [pscustomobject]@{
                PSTypeName = 'Opus.InventorOwnedProcess'
                App = $app
                Process = $process
                Pid = $pidFound
                Hwnd = $window
                StartTimeUtc = $start
                SessionId = $session
                OwnerSid = $ownerSid
                Path = $image.FileName
                ImageVersion = $image.FileVersionInfo.FileVersion
                ProtectedProcessIds = @($before | Sort-Object)
                DisplayVersion = $null
                BuildIdentifier = $null
            }
        } finally {
            if ($null -eq $owned) { $process.Dispose() }
        }

        $ready = $false
        do {
            try { $ready = [bool]$app.Ready }
            catch [Runtime.InteropServices.COMException] { $ready = $false }
            if ($ready) { break }
            Start-Sleep -Milliseconds 100
        } while ($timer.Elapsed.TotalSeconds -lt $ReadyTimeoutSeconds)
        if (-not $ready -or $timer.Elapsed.TotalSeconds -ge $ReadyTimeoutSeconds) {
            throw 'Het eigen Inventor-proces bevestigde geen gereedheid binnen de wachttijd.'
        }
        Assert-OwnedInventorProcess -Owned $owned -Application $app -RequireEmpty
        $owned.DisplayVersion = [string]$app.SoftwareVersion.DisplayVersion
        $owned.BuildIdentifier = [long]$app.SoftwareVersion.BuildIdentifier
        return $owned
    } catch {
        if ($null -ne $owned) {
            try {
                $closed = Close-OwnedInventorProcess -Owned $owned
                if (-not $closed.ExitConfirmed) {
                    Write-Warning "De eigen Inventor-proefsessie $($owned.Pid) bevestigde geen afsluiting."
                }
            } catch {
                Write-Warning "De eigen Inventor-proefsessie $($owned.Pid) kon niet veilig worden afgesloten."
            } finally { $owned.Process.Dispose() }
        }
        if ([Runtime.InteropServices.Marshal]::IsComObject($app)) {
            [void][Runtime.InteropServices.Marshal]::ReleaseComObject($app)
        }
        throw
    }
}
