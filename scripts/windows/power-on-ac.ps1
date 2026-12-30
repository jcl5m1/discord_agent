<#
  power-on-ac.ps1: the PC turns on when mains power returns. No BIOS setup is necessary.
  Only for this hardware: Gigabyte B550M K with an AMD family 19h model 50h processor (Ryzen 5 5500).

  Register: FCH PMx5B (RtcShadow) at physical address 0xFED8035B.
    Bits 1:0  power-failure option: 00 = off, 01 = on, 11 = previous state. Bit 2 must be 1.
    Bits 7:4  the hardware copies bits 3:0 to here.
  Sources: AMD 55901 (PPR family 19h model 11h, volume 5), AMD 51205 section 3.6, and coreboot
  src/soc/amd/common/block/pm/pmlib.c (coreboot calls it also for this processor, "cezanne").
  The BIOS writes the register again at each boot. Thus a task writes it after each boot.

  Use (administrator):
    -Check    read and test only
    (none)    test, then set "on"
    -Install  copy to C:\ProgramData\power-on-ac, register the task, run the task one time
    -Remove   put the old option back, then delete the task and the folder
#>
param([switch]$Check, [switch]$Install, [switch]$Remove)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Dir = 'C:\ProgramData\power-on-ac'
$Log = "$Dir\power-on-ac.log"
$Original = "$Dir\original.txt"
$Task = 'power-on-ac'
$Pm = [uint64]0xFED80300L
$Reg = [uint64]0xFED8035BL    # the only address that this script writes

function Write-Line([string]$text) {
    $line = '{0} {1}' -f (Get-Date -Format s), $text
    Write-Output $line
    if (Test-Path $Dir) {
        $old = @(if (Test-Path $Log) { Get-Content $Log -Tail 199 })
        try { Set-Content $Log ($old + $line) -Encoding ascii } catch { Write-Output "no log: $_" }
    }
}
function Read-Mem([uint64]$address) {
    [int](Invoke-CimMethod -InputObject $script:Gsa -MethodName MEMRead8 -Arguments @{ addr = $address }).data
}
function Connect-Checked {
    # Stop with an error if one fact about the machine is not as expected. Return the register value.
    for ($i = 0; ; $i++) {
        try {
            $board = Get-CimInstance Win32_BaseBoard
            $cpu = @(Get-CimInstance Win32_Processor)[0]
            $script:Gsa = @(Get-CimInstance -Namespace root\wmi -ClassName GSA1_ACPIMethod)[0]
            if ($script:Gsa) { break }
            throw 'GSA1_ACPIMethod has no instance'
        } catch { if ($i -ge 5) { throw }; Start-Sleep 5 }   # WMI can be late after a boot
    }
    if ($board.Manufacturer -notlike 'Gigabyte*' -or $board.Product.Trim() -ne 'B550M K') { throw "wrong board: $($board.Product)" }
    if ($cpu.Manufacturer -ne 'AuthenticAMD' -or $cpu.Description -notmatch '^AMD64 Family 25 Model 80 ') { throw "wrong CPU: $($cpu.Description)" }
    # The block must decode: 0xFED80000 shows the PCI header of the FCH SMBus device (1022:790B, revision 51h).
    $id = (0, 1, 2, 3, 8 | ForEach-Object { '{0:x2}' -f (Read-Mem (0xFED80000L + $_)) }) -join ' '
    if ($id -ne '22 10 0b 79 51') { throw "wrong FCH id: $id" }
    # PMx00 bit 4 = SMBus I/O on, PMx01 = SMBus I/O base 0x0B00 (Linux i2c-piix4 reads the same two bytes).
    if (-not ((Read-Mem $Pm) -band 0x10) -or (Read-Mem ($Pm + 1)) -ne 0x0B) { throw 'wrong SMBus base in the PM block' }
    $v = Read-Mem $Reg
    if ($v -ne (Read-Mem $Reg)) { throw 'the register is not stable' }
    # Known pattern: both nibbles are equal, bit 2 = 1, bit 3 = 0.
    if (($v -shr 4) -ne ($v -band 0xF) -or ($v -band 0xC) -ne 4) { throw ('unknown register pattern 0x{0:x2}' -f $v) }
    $v
}
function Set-Option([int]$option) {
    $old = Connect-Checked
    if (($old -band 3) -eq $option) { return ('no change, 0x{0:x2}' -f $old) }
    if (-not (Test-Path $Original) -and (Test-Path $Dir)) { Set-Content $Original $old -Encoding ascii }
    $new = ($old -band 0xFC) -bor $option
    Invoke-CimMethod -InputObject $script:Gsa -MethodName MEMWrite8 -Arguments @{ addr = $Reg; data = [byte]$new } | Out-Null
    Start-Sleep -Milliseconds 200
    $now = Read-Mem $Reg
    if (($now -band 0xF) -ne ($new -band 0xF)) { throw ('read back 0x{0:x2} after a write of 0x{1:x2}, old 0x{2:x2}' -f $now, $new, $old) }
    'old 0x{0:x2}, wrote 0x{1:x2}, now 0x{2:x2}' -f $old, $new, $now
}

try {
    if ($Check) {
        Write-Output ('checks OK, PMx5B = 0x{0:x2}' -f (Connect-Checked))
    } elseif ($Install) {
        Connect-Checked | Out-Null
        if (Test-Path $Dir) { throw "$Dir exists: use -Remove first" }
        # Only SYSTEM and Administrators can write. The owner is Administrators, not the user.
        New-Item -ItemType Directory $Dir | Out-Null
        $acl = New-Object Security.AccessControl.DirectorySecurity
        $acl.SetSecurityDescriptorSddlForm('O:BAG:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)')
        Set-Acl $Dir $acl
        Copy-Item $PSCommandPath "$Dir\power-on-ac.ps1"
        & icacls "$Dir\power-on-ac.ps1" /setowner '*S-1-5-32-544' /q | Out-Null
        if ($LASTEXITCODE) { throw 'icacls /setowner failed' }
        # Fast Startup and a resume do not start a boot trigger. Thus the task also has event triggers:
        # Kernel-Boot 27 (all boot types), Kernel-Power 107 and Power-Troubleshooter 1 (resume).
        $query = '<QueryList><Query Id="0" Path="System"><Select Path="System">' +
            "*[System[Provider[@Name='Microsoft-Windows-Kernel-Boot'] and EventID=27]] or " +
            "*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and EventID=107]] or " +
            "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]" +
            '</Select></Query></QueryList>'
        $xml = @"
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Sets the AMD FCH option "turn on when mains power returns" after each boot. Remove: $Dir\power-on-ac.ps1 -Remove</Description></RegistrationInfo>
  <Triggers>
    <BootTrigger/>
    <EventTrigger><Subscription>$([Security.SecurityElement]::Escape($query))</Subscription></EventTrigger>
    <CalendarTrigger><StartBoundary>2026-01-01T12:00:00</StartBoundary><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>Queue</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable><ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe</Command>
    <Arguments>-NoProfile -NonInteractive -ExecutionPolicy Bypass -File $Dir\power-on-ac.ps1</Arguments>
  </Exec></Actions>
</Task>
"@
        Register-ScheduledTask -TaskName $Task -Xml $xml | Out-Null
        Start-ScheduledTask -TaskName $Task
        Write-Output "installed: $Dir, task $Task"
    } elseif ($Remove) {
        if (Get-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $Task -Confirm:$false }
        try {
            if (Test-Path $Original) { Write-Output (Set-Option ([int](Get-Content $Original -TotalCount 1) -band 3)) }
        } catch { Write-Output "register not restored ($_). The BIOS sets it at the next boot." }
        if (Test-Path $Dir) { Remove-Item $Dir -Recurse -Force }
        Write-Output 'removed'
    } else {
        Write-Line (Set-Option 1)
    }
} catch {
    Write-Line "STOP, nothing more done: $_"
    exit 1
}
