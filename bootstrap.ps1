<#
.SYNOPSIS
  AI Studio bootstrap for Windows.

.DESCRIPTION
  Installs WSL2 with Ubuntu 24.04 when it is missing, copies this kit into Ubuntu and runs bootstrap.sh there.
  Idempotent and resumable. Run it again after the restart that WSL needs, or after any stop; finished steps
  are checked and skipped. Progress is kept in %LOCALAPPDATA%\AIStudio\bootstrap-state.txt.

  The script needs administrator rights only once, to turn on WSL. It asks before that.
  It never deletes WSL or Ubuntu. Removing those deletes all Linux files and is left to you.
  With -AutoStart it puts a shortcut in your Startup folder that runs "aistudio run-all" minimized at sign-in.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\bootstrap.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\bootstrap.ps1 -Project ~/projekt/ekonomiassistent -AutoStart

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\bootstrap.ps1 -Uninstall
#>
[CmdletBinding()]
param(
  [string]$Distro = "Ubuntu-24.04",
  [string]$Project = "",
  [switch]$AutoStart,
  [switch]$WithPodman,
  [switch]$PrepareNetwork,
  [switch]$Yes,
  [switch]$Status,
  [switch]$Uninstall
)

# Native commands report through exit codes. "Continue" keeps PowerShell 5.1 from turning their stderr into errors.
$ErrorActionPreference = "Continue"
$env:WSL_UTF8 = "1"
$StateDir = Join-Path $env:LOCALAPPDATA "AIStudio"
$StateFile = Join-Path $StateDir "bootstrap-state.txt"
$Shortcut = Join-Path ([Environment]::GetFolderPath("Startup")) "AI Studio team.lnk"
# Started through wsl.exe's own shell, so the single quotes below are read by bash.
$RunAllArgs = "-d $Distro -- bash -lc 'mkdir -p ~/.aistudio && exec ~/.local/bin/aistudio run-all >> ~/.aistudio/run-all.log 2>&1'"
$KitWin = $PSScriptRoot
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null

function Say([string]$Msg) { Write-Host ""; Write-Host "== $Msg" -ForegroundColor Cyan }
function Info([string]$Msg) { Write-Host "   $Msg" }
function Warn([string]$Msg) { Write-Host "   OBS $Msg" -ForegroundColor Yellow }

function Mark([string]$Step, [string]$State, [string]$Detail) {
  $lines = @()
  if (Test-Path $StateFile) {
    $lines = @(Get-Content -Path $StateFile -Encoding UTF8 | Where-Object { -not $_.StartsWith("$Step|") })
  }
  $lines += ("{0}|{1}|{2}|{3}" -f $Step, $State, (Get-Date -Format "yyyy-MM-dd HH:mm"), $Detail)
  Set-Content -Path $StateFile -Value $lines -Encoding UTF8
}

function Ask([string]$Question, [string]$Default = "y") {
  if ($Yes) { return $true }
  $hint = "j/N"
  if ($Default -eq "y") { $hint = "J/n" }
  $a = Read-Host "   $Question [$hint]"
  if ([string]::IsNullOrWhiteSpace($a)) { $a = $Default }
  return ($a -match "^[JjYy]")
}

function Test-Admin {
  $id = [Security.Principal.WindowsIdentity]::GetCurrent()
  $p = New-Object Security.Principal.WindowsPrincipal($id)
  return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Clean([object]$Lines) {
  # wsl.exe may answer in UTF-16; strip the NUL characters that then appear.
  return @($Lines | ForEach-Object { ([string]$_) -replace "`0", "" } | ForEach-Object { $_.Trim() } |
           Where-Object { $_ -ne "" })
}

function Get-Distros {
  $out = & wsl.exe --list --quiet
  if ($LASTEXITCODE -ne 0) { return @() }
  return Clean $out
}

function Wsl-Quiet([string]$Command) {
  # For commands that ask nothing. The command runs in Ubuntu's bash; use single quotes inside it, never double.
  & wsl.exe -d $Distro -e bash -lc $Command | Out-Host
  return $LASTEXITCODE
}

function Test-LinuxPath([string]$Path) {
  # The path passes through two shells. Paths with spaces, quotes or dollar signs are refused rather than mangled.
  return -not ($Path -match '[\s''"$`]')
}

# ---------------------------------------------------------------------------------------------- status/uninstall
if ($Status) {
  if (Test-Path $StateFile) { Get-Content -Path $StateFile -Encoding UTF8 } else { Info "Ingen installation påbörjad." }
  if ((Get-Distros) -contains $Distro) { $null = Wsl-Quiet "~/ai-studio-kit/bootstrap.sh --status" }
  exit 0
}

if ($Uninstall) {
  Say "Avinstallation"
  if (Test-Path $Shortcut) {
    Remove-Item -Force $Shortcut
    Info "tog bort autostarten ($Shortcut)"
  }
  if ((Get-Distros) -contains $Distro) {
    $null = Wsl-Quiet "test -x ~/ai-studio-kit/bootstrap.sh && ~/ai-studio-kit/bootstrap.sh --uninstall"
  }
  Remove-Item -Recurse -Force $StateDir -ErrorAction SilentlyContinue
  Info "WSL och $Distro lämnas kvar. Vill du ta bort Ubuntu helt (alla filer i Linux försvinner) kör du"
  Info "wsl --unregister $Distro"
  exit 0
}

# ---------------------------------------------------------------------------------------------- steps
Write-Host "AI Studio bootstrap för Windows. Säkert att avbryta och köra igen."

Say "1. Windows"
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 19041) {
  Info "Windows build $build är för gammal. WSL2 kräver Windows 10 version 2004 (build 19041) eller Windows 11."
  Mark "windows" "failed" "build $build"
  exit 1
}
Info "build $build"
Mark "windows" "ok" "build $build"

Say "2. WSL2"
$wslReady = $false
if (Get-Command wsl.exe -ErrorAction SilentlyContinue) {
  & wsl.exe --status *> $null
  $wslReady = ($LASTEXITCODE -eq 0)
}
if (-not $wslReady) {
  Info "WSL är inte påslaget. Det kräver administratörsrätt en gång och sedan en omstart."
  if (-not (Ask "Slå på WSL och installera $Distro nu?")) {
    Mark "wsl" "manual" "kör wsl --install -d $Distro i en PowerShell med administratörsrätt"
    exit 1
  }
  if (Test-Admin) {
    & wsl.exe --install -d $Distro
    if ($LASTEXITCODE -ne 0) {
      Warn "wsl.exe --install avslutades med kod $LASTEXITCODE."
      Mark "wsl" "failed" "wsl --install avslutades med kod $LASTEXITCODE"
      exit 1
    }
  } else {
    Info "Ett UAC-fönster frågar om lov."
    try {
      $proc = Start-Process -FilePath "wsl.exe" -ArgumentList @("--install", "-d", $Distro) -Verb RunAs -Wait -PassThru -ErrorAction Stop
    } catch {
      Warn "Administratörsfrågan (UAC) avbröts eller misslyckades."
      Mark "wsl" "manual" "kör wsl --install -d $Distro i en PowerShell med administratörsrätt"
      exit 1
    }
    if ($proc.ExitCode -ne 0) {
      Warn "wsl.exe --install avslutades med kod $($proc.ExitCode)."
      Mark "wsl" "failed" "wsl --install avslutades med kod $($proc.ExitCode)"
      exit 1
    }
  }
  Mark "wsl" "reboot" "WSL installerat, omstart krävs"
  Say "Starta om datorn och kör bootstrap.ps1 igen. Det fortsätter där det slutade."
  exit 0
}
Info "WSL är påslaget"
Mark "wsl" "ok" "påslaget"

Say "3. $Distro"
if ((Get-Distros) -notcontains $Distro) {
  Info "Installerar $Distro. Ubuntu frågar efter ett användarnamn och ett lösenord."
  Info "Välj något du minns. Lösenordet behövs när paket installeras. Skriv exit när du ser prompten."
  & wsl.exe --install -d $Distro
  if ((Get-Distros) -notcontains $Distro) {
    Mark "distro" "manual" "kör wsl --install -d $Distro, skapa användaren och kör bootstrap.ps1 igen"
    Warn "$Distro syns inte ännu. Om ett Ubuntu-fönster är öppet, gör klart det och kör bootstrap.ps1 igen."
    exit 1
  }
}
$verbose = Clean (& wsl.exe --list --verbose)
$row = $verbose | Where-Object { $_ -match ('(^|\s)' + [regex]::Escape($Distro) + '\s') } | Select-Object -First 1
if ($row -and ($row -match '\s1$')) {
  Info "$Distro kör WSL1. Byter till WSL2, det tar några minuter."
  & wsl.exe --set-version $Distro 2
  if ($LASTEXITCODE -ne 0) {
    Warn "Kunde inte byta $Distro till WSL2 (exit $LASTEXITCODE)."
    Mark "distro" "failed" "wsl --set-version $Distro 2 misslyckades"
    exit 1
  }
}
$who = Clean (& wsl.exe -d $Distro -e whoami)
if ($LASTEXITCODE -ne 0 -or -not $who) {
  Warn "Kunde inte läsa användaren i $Distro (exit $LASTEXITCODE)."
  Mark "distro" "failed" "whoami i $Distro misslyckades"
  exit 1
}
if ($who -contains "root") {
  Warn "Standardanvändaren i $Distro är root. AI Studio ska köras som en vanlig användare."
  Warn "MANUAL.md, avsnittet Felsökning, visar kommandona som skapar en användare. Kör sedan bootstrap.ps1 igen."
  Mark "distro" "manual" "skapa en vanlig användare i $Distro"
  exit 1
}
Info "$Distro med användaren $who"
Mark "distro" "ok" "$Distro"

Say "4. Kitet till Ubuntu"
$kitLinux = (Clean (& wsl.exe -d $Distro -e wslpath -a $KitWin)) | Select-Object -First 1
if (-not $kitLinux) {
  Mark "kit" "failed" "wslpath kunde inte översätta $KitWin"
  exit 1
}
if ($kitLinux.Contains("'")) {
  Warn "Kitets sökväg innehåller ett apostroftecken ($KitWin). Flytta kitmappen, till exempel till C:\ai-studio."
  Mark "kit" "manual" "flytta kitet till en sökväg utan apostrof"
  exit 1
}
$copy = 'rm -rf ~/ai-studio-kit.new && cp -r ''' + $kitLinux + '/.'' ~/ai-studio-kit.new && ' +
        'chmod -R go-w ~/ai-studio-kit.new && ' +
        'find ~/ai-studio-kit.new -name ''*.sh'' -exec sed -i ''s/\r$//'' {} + && ' +
        'chmod +x ~/ai-studio-kit.new/bootstrap.sh && rm -rf ~/ai-studio-kit && mv ~/ai-studio-kit.new ~/ai-studio-kit'
if ((Wsl-Quiet $copy) -ne 0) {
  Mark "kit" "failed" "kopieringen till ~/ai-studio-kit misslyckades"
  exit 1
}
Info "kopierat till ~/ai-studio-kit i $Distro"
Mark "kit" "ok" "~/ai-studio-kit"

Say "5. Installation i Ubuntu (bootstrap.sh)"
$shArgs = @()
if ($Project) {
  if (-not (Test-LinuxPath $Project)) {
    Warn "Projektsökvägen får inte innehålla mellanslag eller citattecken. Flytta projektet eller byt namn."
    Mark "linux" "manual" "projektsökväg med mellanslag"
    exit 1
  }
  $shArgs += @("--project", $Project)
}
if ($WithPodman) { $shArgs += "--with-podman" }
if ($PrepareNetwork) { $shArgs += "--prepare-network" }
if ($Yes) { $shArgs += "--yes" }
$shCommand = "~/ai-studio-kit/bootstrap.sh " + ($shArgs -join " ")
# Run at top level, outside any function, so bootstrap.sh keeps the console and can ask its questions.
& wsl.exe -d $Distro -e bash -lc $shCommand
$code = $LASTEXITCODE
if ($code -eq 0) { Mark "linux" "ok" "bootstrap.sh klar" } else { Mark "linux" "manual" "bootstrap.sh har steg kvar" }

if ($AutoStart) {
  Say "6. Automatisk start vid inloggning"
  if ($code -ne 0) {
    Warn "Hoppar över -AutoStart eftersom bootstrap.sh har steg kvar eller misslyckades."
    Mark "autostart" "manual" "slutför bootstrap.sh och kör igen med -Project och -AutoStart"
  } elseif (-not $Project) {
    Warn "-AutoStart behöver -Project. Hoppar över."
    Mark "autostart" "manual" "kör igen med -Project och -AutoStart"
  } else {
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut($Shortcut)
    $lnk.TargetPath = Join-Path $env:SystemRoot "System32\wsl.exe"
    $lnk.Arguments = $RunAllArgs
    $lnk.WindowStyle = 7
    $lnk.Description = "Starts the AI Studio team in WSL at sign-in"
    $lnk.Save()
    Info "Teamet startar minimerat när du loggar in. Det startar nu också."
    Start-Process -FilePath (Join-Path $env:SystemRoot "System32\wsl.exe") -ArgumentList $RunAllArgs -WindowStyle Minimized
    Info "Autostarten tas bort med powershell -ExecutionPolicy Bypass -File .\bootstrap.ps1 -Uninstall"
    Mark "autostart" "ok" "genväg i Autostart-mappen"
  }
}

Say "Läget"
Get-Content -Path $StateFile -Encoding UTF8 | ForEach-Object { Info $_ }
if ($code -ne 0) {
  Info "Det finns steg kvar i Ubuntu. Följ listan ovan och kör bootstrap.ps1 igen, eller öppna Ubuntu och kör"
  Info "~/ai-studio-kit/bootstrap.sh"
  exit 1
}
exit 0
