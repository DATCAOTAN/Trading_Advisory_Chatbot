#Requires -Version 5.1
# Plan and Verify are read-only. Provision requires separate operator approval.
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [ValidateSet('Plan', 'Provision', 'Verify')][string]$Mode = 'Plan',
    [string]$IsoPath,
    [ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$IsoSha256
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$name = 'TradingAI-G3-Windows'
$root = 'D:\TradingAI_G3_Windows'
$disk = Join-Path $root 'windows.vhdx'
$marker = 'TradingAI G3 offline Windows 10 x64 math research / v2'
$guestRam = 2GB
$vhdCapacity = 40GB
$minCreateDisk = 50GB
$minOperationalDisk = 15GB
$minBootRam = 4GB

function Get-LocalIso([string]$Path) {
    if ($Path -notmatch '^[A-Za-z]:\\' -or [IO.Path]::GetExtension($Path) -ine '.iso') {
        throw 'ISO_PATH_NOT_ABSOLUTE_LOCAL_ISO'
    }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item -isnot [IO.FileInfo] -or $item.Length -le 0 -or
        $item.FullName.StartsWith("$root\", [StringComparison]::OrdinalIgnoreCase)) {
        throw 'ISO_NOT_PLAIN_EXTERNAL_FILE'
    }
    for ($entry = $item; $null -ne $entry; ) {
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'ISO_REPARSE_PATH_REFUSED' }
        if ($entry -is [IO.FileInfo]) { $entry = $entry.Directory } else { $entry = $entry.Parent }
    }
    $volume = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$($item.FullName.Substring(0,2))'"
    if ($null -eq $volume -or $volume.DriveType -ne 3) { throw 'ISO_DRIVE_NOT_LOCAL_FIXED' }
    return $item.FullName
}

function Assert-G3Off($Vm, [string]$Media) {
    if ($Vm.Name -cne $name -or $Vm.Notes -cne $marker -or $Vm.State -ne 'Off' -or
        $Vm.Generation -ne 2 -or $Vm.AutomaticStartAction -ne 'Nothing' -or $Vm.CheckpointType -ne 'Disabled' -or
        $Vm.AutomaticCheckpointsEnabled -or $Vm.MemoryStartup -ne $guestRam -or $Vm.DynamicMemoryEnabled -or $Vm.ProcessorCount -ne 2 -or
        ($Vm.Path -ine $root -and -not $Vm.Path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase))) {
        throw 'G3_VM_IDENTITY_STATE_OR_RESOURCE_MISMATCH'
    }
    if (@(Get-VMNetworkAdapter -VM $Vm).Count -or
        @(Get-VMIntegrationService -VM $Vm | Where-Object Enabled).Count -or
        @(Get-VMComPort -VM $Vm | Where-Object Path).Count) {
        throw 'G3_VM_COMMUNICATION_DEVICE_PRESENT'
    }
    $dvd = @(Get-VMDvdDrive -VM $Vm)
    $disks = @(Get-VMHardDiskDrive -VM $Vm)
    $firmware = Get-VMFirmware -VM $Vm
    if ($dvd.Count -ne 1 -or $dvd[0].Path -ine $Media -or $disks.Count -ne 1 -or $disks[0].Path -ine $disk -or
        $firmware.SecureBoot -ne 'On' -or $firmware.SecureBootTemplate -ne 'MicrosoftWindows' -or
        -not (Get-VMSecurity -VM $Vm).TpmEnabled) {
        throw 'G3_VM_MEDIA_OR_FIRMWARE_MISMATCH'
    }
    $vhd = Get-VHD -Path $disk
    if ($vhd.Size -ne $vhdCapacity -or $vhd.VhdType -ne 'Dynamic' -or $vhd.ParentPath) { throw 'G3_VM_DISK_MISMATCH' }
    [pscustomobject]@{ Status = 'VERIFIED_OFF_HOST_CONFIGURATION_ONLY'; VM = $name; State = [string]$Vm.State
        BootAllowedByScript = $false; GuestIsolation = 'NOT_VERIFIED'; NativeRuntime = 'BLOCKED_PENDING_GUEST_ISOLATION' }
}

$os = Get-CimInstance Win32_OperatingSystem
$hostInfo = Get-CimInstance Win32_ComputerSystem
$destination = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='D:'"
$freeDisk = if ($destination) { [long]$destination.FreeSpace } else { 0 }
$freeRam = [long]$os.FreePhysicalMemory * 1KB
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
$commands = @('Get-VM','New-VM','New-VHD','Get-VHD','Set-VM','Set-VMProcessor','Get-VMNetworkAdapter',
    'Remove-VMNetworkAdapter','Get-VMIntegrationService','Disable-VMIntegrationService','Get-VMComPort',
    'Get-VMDvdDrive','Add-VMDvdDrive','Set-VMDvdDrive','Get-VMHardDiskDrive','Add-VMHardDiskDrive','Get-VMFirmware',
    'Set-VMFirmware','Set-VMKeyProtector','Enable-VMTPM','Get-VMSecurity')
$missing = @($commands | Where-Object { -not (Get-Command $_ -ErrorAction SilentlyContinue) })
$inventory = @()
$inventoryReadable = $false
if ($missing -notcontains 'Get-VM') {
    try { $inventory = @(Get-VM); $inventoryReadable = $true } catch {
        if ($Mode -ne 'Plan') { throw }
        Write-Verbose $_.Exception.Message
    }
}
$existing = @($inventory | Where-Object Name -eq $name)
$blockers = @()
if (-not $admin) { $blockers += 'OPERATOR_ELEVATION_REQUIRED' }
if (-not $inventoryReadable) { $blockers += 'HYPERV_INVENTORY_UNAVAILABLE' }
$vmms = Get-Service vmms -ErrorAction SilentlyContinue
if ($missing.Count -or -not $hostInfo.HypervisorPresent -or -not $vmms -or $vmms.Status -ne 'Running') {
    $blockers += 'HYPERV_RUNTIME_OR_CMDLETS_UNAVAILABLE'
}
if (-not $destination -or $destination.DriveType -ne 3 -or $destination.FileSystem -notin @('NTFS','ReFS')) {
    $blockers += 'G3_FIXED_LOCAL_NTFS_OR_REFS_REQUIRED'
}
if ($Mode -eq 'Verify') {
    if ($freeDisk -lt $minOperationalDisk) { $blockers += 'G3_HOST_DISK_BELOW_15_GIB_OPERATIONAL_RESERVE' }
} elseif ($freeDisk -lt $minCreateDisk) { $blockers += 'G3_HOST_DISK_BELOW_50_GIB_BEFORE_CREATION' }
if ($freeRam -lt $minBootRam) { $blockers += 'G3_HOST_RAM_BELOW_4_GIB' }
if ($Mode -ne 'Verify' -and ($existing.Count -or (Test-Path -LiteralPath $root))) {
    $blockers += 'G3_VM_NAME_OR_DESTINATION_OCCUPIED'
}

$isoLock = $null
try {
    if (-not $IsoPath -or -not $IsoSha256) {
        $blockers += 'WINDOWS_ISO_AND_INDEPENDENT_SHA256_REQUIRED'
    } else {
        $media = Get-LocalIso $IsoPath
        $isoLock = [IO.File]::Open($media, 'Open', 'Read', 'Read')
        if ((Get-FileHash -InputStream $isoLock -Algorithm SHA256).Hash -ine $IsoSha256) { throw 'WINDOWS_ISO_SHA256_MISMATCH' }
    }
    if ($Mode -eq 'Plan') {
        [pscustomobject]@{ Status = $(if ($blockers.Count) {'BLOCKED'} else {'READY_FOR_OPERATOR_REVIEW'})
            VM = $name; Destination = $root; Guest = 'Windows 10 x64 offline'; Generation = 2; vCPU = 2
            RamGiB = $guestRam / 1GB; VhdType = 'Dynamic'; VhdCapacityGiB = $vhdCapacity / 1GB
            MinCreationFreeDiskGiB = $minCreateDisk / 1GB; MinOperationalFreeDiskGiB = $minOperationalDisk / 1GB
            MinPreBootAvailableRamGiB = $minBootRam / 1GB
            AvailableRamGiB = [Math]::Round($freeRam / 1GB, 2); DestinationFreeGiB = [Math]::Round($freeDisk / 1GB, 2)
            Inventory = @($inventory | Select-Object Name, State, Generation); Blockers = $blockers; MissingCmdlets = $missing
            BootAllowedByScript = $false; NativeRuntime = 'BLOCKED_PENDING_GUEST_ISOLATION' }
        return
    }
    if ($blockers.Count) { throw ($blockers -join ', ') }
    if ($Mode -eq 'Verify') {
        if (-not $isoLock -or $existing.Count -ne 1) { throw 'G3_VERIFY_REQUIRES_VM_AND_PINNED_ISO' }
        Assert-G3Off $existing[0] $media
        return
    }
    if (-not $PSCmdlet.ShouldProcess($name, "Create new Generation 2 VM and dynamic 40 GiB disk at $root, leave OFF")) { return }
    New-Item -ItemType Directory -Path $root | Out-Null
    New-VHD -Path $disk -SizeBytes $vhdCapacity -Dynamic | Out-Null
    $vm = New-VM -Name $name -Generation 2 -MemoryStartupBytes $guestRam -Path $root -NoVHD
    Set-VM -VM $vm -Notes $marker -AutomaticStartAction Nothing -AutomaticStopAction TurnOff -CheckpointType Disabled -AutomaticCheckpointsEnabled $false -StaticMemory
    Set-VMProcessor -VM $vm -Count 2
    Get-VMNetworkAdapter -VM $vm | Remove-VMNetworkAdapter
    Get-VMIntegrationService -VM $vm | Where-Object Enabled | Disable-VMIntegrationService
    Set-VMKeyProtector -VM $vm -NewLocalKeyProtector
    Enable-VMTPM -VM $vm
    Add-VMHardDiskDrive -VM $vm -Path $disk
    $existingDvd = @(Get-VMDvdDrive -VM $vm)
    if ($existingDvd.Count -gt 1 -or ($existingDvd.Count -eq 1 -and $existingDvd[0].Path)) {
        throw 'G3_FRESH_VM_UNEXPECTED_DVD'
    }
    $dvd = if ($existingDvd.Count) { Set-VMDvdDrive -VMDvdDrive $existingDvd[0] -Path $media -Passthru }
           else { Add-VMDvdDrive -VM $vm -Path $media -Passthru }
    Set-VMFirmware -VM $vm -EnableSecureBoot On -SecureBootTemplate MicrosoftWindows -FirstBootDevice $dvd
    Assert-G3Off (Get-VM -Id $vm.Id) $media
} finally {
    if ($null -ne $isoLock) { $isoLock.Dispose() }
}
