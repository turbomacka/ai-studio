#!/usr/bin/env bash
# AI Studio bootstrap for Ubuntu on WSL2, or any Linux with user namespaces or podman.
#
# Idempotent and resumable. Every step checks the real state of the machine first, so running the script again
# only finishes what is missing. Progress is recorded in $AISTUDIO_HOME/bootstrap-state.txt.
#
# The script never stores credentials, never edits existing user configuration, and asks before anything that
# needs sudo. Sign-ins are done by you, with each vendor's own CLI.
set -uo pipefail

KIT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIS_HOME="${AISTUDIO_HOME:-$HOME/.aistudio}"
BIN_DIR="${AISTUDIO_BIN:-$HOME/.local/bin}"
STATE="$AIS_HOME/bootstrap-state.txt"
REPORT="$AIS_HOME/bootstrap-report.txt"
YES=0
NO_AGENTS=0
WITH_PODMAN=0
NO_SMOKE=0
PROJECT=""
PREPARE_NET=""
ACTION="install"
PURGE=0

usage() {
  cat <<'EOF'
Användning   ./bootstrap.sh [alternativ]

  --project SÖKVÄG     förbered ett projekt (git-förråd) för teamet
  --prepare-network    låt beroendesteget i sandlådan hämta paket från nätet (beslut D7)
  --with-podman        installera podman som kontrollsandlåda (kräver sudo)
  --no-agents          installera inga agentverktyg
  --no-smoke           hoppa över röktestet mot de riktiga agenterna
  --yes                svara ja på alla frågor som inte kräver dig personligen
  --status             visa hur långt installationen har kommit
  --uninstall          ta bort AI Studio-motorn och startskriptet (projekt och agentverktyg lämnas kvar)
  --purge              tillsammans med --uninstall, ta också bort tillstånd och loggar i ~/.aistudio
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y) YES=1 ;;
    --no-agents) NO_AGENTS=1 ;;
    --no-smoke) NO_SMOKE=1 ;;
    --with-podman) WITH_PODMAN=1 ;;
    --project) PROJECT="${2:-}"; shift ;;
    --prepare-network) PREPARE_NET=1 ;;
    --status) ACTION="status" ;;
    --uninstall) ACTION="uninstall" ;;
    --purge) PURGE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Okänt alternativ $1"; usage; exit 2 ;;
  esac
  shift
done

export AISTUDIO_HOME="$AIS_HOME"
export AISTUDIO_BIN="$BIN_DIR"
export PATH="$BIN_DIR:$HOME/.local/bin:$PATH"
mkdir -p "$AIS_HOME"
INTERACTIVE=0
if [ -t 0 ] && [ -t 1 ]; then INTERACTIVE=1; fi

say()  { printf '\n== %s\n' "$*"; }
info() { printf '   %s\n' "$*"; }
warn() { printf '   OBS %s\n' "$*"; }

# mark STEP STATUS DETAIL   (status: ok, skipped, manual, failed)
mark() {
  local tmp
  tmp="$(mktemp)"
  if [ -f "$STATE" ]; then grep -v "^$1|" "$STATE" > "$tmp" || true; fi
  printf '%s|%s|%s|%s\n' "$1" "$2" "$(date '+%Y-%m-%d %H:%M')" "$3" >> "$tmp"
  mv "$tmp" "$STATE"
}

# ask QUESTION DEFAULT(y|n). --yes accepts. Without a terminal the default applies.
ask() {
  local q="$1" def="${2:-y}" a hint="j/N"
  [ "$def" = y ] && hint="J/n"
  if [ "$YES" = 1 ]; then return 0; fi
  if [ "$INTERACTIVE" = 0 ]; then [ "$def" = y ]; return; fi
  read -r -p "   $q [$hint] " a
  a="${a:-$def}"
  case "$a" in [JjYy]*) return 0 ;; *) return 1 ;; esac
}

ais() {
  if [ -x "$BIN_DIR/aistudio" ] && grep -q "AI Studio launcher" "$BIN_DIR/aistudio" 2>/dev/null; then
    "$BIN_DIR/aistudio" "$@"
  else
    (cd "$KIT" && PYTHONPATH="$KIT" python3 -m aistudio "$@")
  fi
}

# doctor_level CHECKNAME -> prints "LEVEL|detail" from aistudio doctor --json
doctor_field() {
  ais doctor --json 2>/dev/null | python3 -c '
import json, sys
name = sys.argv[1]
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for c in data.get("checks", []):
    if c["check"] == name:
        print(c["level"] + "|" + c["detail"])
' "$1"
}

# ------------------------------------------------------------------------------------------------ steps
step_system() {
  say "1. System"
  if [ "$(uname -s)" != "Linux" ]; then
    info "AI Studio körs i Linux. I Windows startar du med bootstrap.ps1, som installerar WSL2."
    mark system failed "inte Linux"
    return 1
  fi
  local kernel distro
  kernel="$(uname -r)"
  distro="$(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-Linux}")"
  if grep -qi microsoft /proc/version 2>/dev/null && ! echo "$kernel" | grep -qi "microsoft-standard"; then
    info "Det här är WSL1. Sandlådan behöver WSL2. Kör wsl --set-version <distribution> 2 i PowerShell"
    mark system failed "WSL1"
    return 1
  fi
  info "$distro, kärna $kernel"
  case "$KIT" in
    /mnt/[a-z]/*) warn "Kitet ligger på en Windows-disk ($KIT). Det fungerar, men kopiera det gärna till ~/ för fart." ;;
  esac
  mark system ok "$distro"
}

python_ok() { python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; }

venv_ok() {
  local t rc
  t="$(mktemp -d)"
  python3 -m venv "$t/v" >/dev/null 2>&1
  rc=$?
  rm -rf "$t"
  return $rc
}

step_packages() {
  say "2. Grundpaket"
  local missing=()
  command -v git >/dev/null 2>&1 || missing+=(git)
  if ! command -v gh >/dev/null 2>&1 && command -v apt-cache >/dev/null 2>&1 && apt-cache show gh >/dev/null 2>&1; then
    missing+=(gh)
  fi
  if ! command -v python3 >/dev/null 2>&1 || ! python_ok; then missing+=(python3); fi
  if command -v python3 >/dev/null 2>&1 && ! venv_ok; then missing+=(python3-venv); fi
  command -v curl >/dev/null 2>&1 || missing+=(curl)
  command -v unshare >/dev/null 2>&1 || missing+=(util-linux)
  command -v sha256sum >/dev/null 2>&1 || missing+=(coreutils)
  if [ "$WITH_PODMAN" = 1 ] && ! command -v podman >/dev/null 2>&1; then missing+=(podman uidmap); fi
  if [ ${#missing[@]} -eq 0 ]; then
    local gh_note=""
    command -v gh >/dev/null 2>&1 && gh_note=", gh $(gh --version 2>/dev/null | awk 'NR==1{print $3}')"
    info "git $(git --version | awk '{print $3}'), python $(python3 -c 'import platform; print(platform.python_version())'), curl${gh_note} finns"
    mark packages ok "allt fanns"
    return 0
  fi
  info "Saknas ${missing[*]}"
  if ! command -v apt-get >/dev/null 2>&1; then
    mark packages manual "installera ${missing[*]} med systemets pakethanterare"
    return 1
  fi
  if ask "Installera dem nu med sudo apt-get (du kan behöva skriva ditt lösenord)?" y; then
    if sudo apt-get update -q && sudo apt-get install -y -q "${missing[@]}"; then
      mark packages ok "installerade ${missing[*]}"
      return 0
    fi
    mark packages failed "apt-get misslyckades för ${missing[*]}"
    return 1
  fi
  mark packages manual "sudo apt-get install -y ${missing[*]}"
  return 1
}

install_agent() {  # NAME BINARY INSTALL_COMMAND
  local name="$1" bin="$2" cmd="$3"
  if command -v "$bin" >/dev/null 2>&1; then
    info "$name finns ($("$bin" --version 2>/dev/null | head -1))"
    return 0
  fi
  if [ "$NO_AGENTS" = 1 ]; then
    info "$name saknas och installeras inte (--no-agents)"
    return 1
  fi
  if ask "Installera $name med leverantörens officiella installerare?" y; then
    info "$cmd"
    if bash -c "$cmd"; then
      hash -r
      if command -v "$bin" >/dev/null 2>&1; then
        info "$name installerat"
        return 0
      fi
    fi
    warn "$name kunde inte installeras automatiskt"
  fi
  return 1
}

step_agents() {
  say "3. Agentverktyg"
  local fails=()
  install_agent "Claude Code" claude "curl -fsSL https://claude.ai/install.sh | bash" || fails+=(claude)
  install_agent "Codex CLI" codex "curl -fsSL https://chatgpt.com/codex/install.sh | sh" || fails+=(codex)
  install_agent "Antigravity CLI" agy "curl -fsSL https://antigravity.google/cli/install.sh | bash" || fails+=(agy)
  if [ ${#fails[@]} -eq 0 ]; then
    mark agents ok "claude, codex och agy finns"
    return 0
  fi
  mark agents manual "installera ${fails[*]} enligt MANUAL.md"
  return 1
}

step_engine() {
  say "4. AI Studio-motorn"
  local args=(setup)
  if ! command -v podman >/dev/null 2>&1 && ! { command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; }; then
    args+=(--no-image)
  fi
  info "installerar eller kontrollerar motor $(cat "$KIT/VERSION") (ett självtest körs vid ny version, ungefär en halv minut)"
  if (cd "$KIT" && PYTHONPATH="$KIT" python3 -m aistudio "${args[@]}"); then
    mark engine ok "$("$BIN_DIR/aistudio" --version 2>/dev/null | awk '{print $2}')"
    return 0
  fi
  mark engine failed "aistudio setup misslyckades"
  return 1
}

step_sandbox() {
  say "5. Kontrollsandlåda"
  local f level detail
  f="$(doctor_field "check sandbox")"
  level="${f%%|*}"
  detail="${f#*|}"
  if [ "$level" = "OK" ]; then
    info "$detail"
    mark sandbox ok "$detail"
    return 0
  fi
  info "Ingen sandlåda fungerar här ($detail)"
  if command -v apt-get >/dev/null 2>&1 && ask "Installera podman med sudo apt-get som sandlåda?" y; then
    if sudo apt-get update -q && sudo apt-get install -y -q podman uidmap && (cd "$KIT" && PYTHONPATH="$KIT" python3 -m aistudio setup); then
      f="$(doctor_field "check sandbox")"
      if [ "${f%%|*}" = "OK" ]; then
        mark sandbox ok "${f#*|}"
        return 0
      fi
    fi
  fi
  mark sandbox manual "ingen sandlåda; installera podman (sudo apt-get install -y podman uidmap) och kör bootstrap igen"
  return 1
}

step_billing() {
  say "6. Debiteringsnycklar"
  local found=()
  for v in ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN OPENAI_API_KEY CODEX_API_KEY GEMINI_API_KEY GOOGLE_API_KEY; do
    if [ -n "${!v:-}" ]; then found+=("$v"); fi
  done
  if [ ${#found[@]} -eq 0 ]; then
    info "inga API-nycklar i miljön"
  else
    warn "${found[*]} är satta. AI Studio skickar dem aldrig vidare till agenterna, så teamet använder"
    warn "dina abonnemang. Andra program i samma terminal kan däremot använda dem."
  fi
  mark billing ok "${found[*]:-inga}"
}

signed_in() {  # AGENT(claude|codex|gemini)
  local f
  f="$(doctor_field "agent $1")"
  case "$f" in
    *"not signed in"*|*"not installed"*|"") return 1 ;;
    *"signed in"*) return 0 ;;
  esac
  return 1
}

step_logins() {
  say "7. Inloggningar (görs av dig, med leverantörernas egna verktyg)"
  local pending=()
  local names=(claude codex gemini)
  local bins=(claude codex agy)
  local cmds=("claude auth login --claudeai" "codex login --device-auth" "agy")
  local i
  for i in 0 1 2; do
    local n="${names[$i]}" b="${bins[$i]}" c="${cmds[$i]}"
    if ! command -v "$b" >/dev/null 2>&1; then
      pending+=("$n (inte installerad)")
      continue
    fi
    if signed_in "$n"; then
      info "$n är inloggad"
      continue
    fi
    if [ "$INTERACTIVE" = 1 ] && ask "Logga in i $n nu med \"$c\"?" y; then
      if [ "$b" = agy ]; then
        info "Antigravity öppnar sin egen vy. Logga in med ditt Google-konto, avsluta sedan med /quit eller Ctrl+C."
      else
        info "Välj ditt abonnemang. Ange aldrig en API-nyckel här."
      fi
      $c || true
      if signed_in "$n"; then
        info "$n är inloggad"
        continue
      fi
    fi
    pending+=("$n med $c")
  done
  if [ ${#pending[@]} -eq 0 ]; then
    mark logins ok "alla tre inloggade"
    return 0
  fi
  mark logins manual "logga in i $(IFS=';'; echo "${pending[*]}")"
  return 1
}

step_decisions() {
  say "8. Dina beslut D1 till D3 och D6 (MANUAL.md beskriver dem utförligare)"
  local open
  open="$(ais mandate show 2>/dev/null | grep -c 'OPEN' || true)"
  if [ "$open" = 0 ]; then
    info "alla beslut är fattade"
    mark decisions ok "D1 D2 D3 D6"
    return 0
  fi
  if [ "$INTERACTIVE" = 0 ]; then
    mark decisions manual "kör aistudio mandate show och fatta besluten"
    return 1
  fi
  local items=(claude codex gemini release)
  local codes=(D1 D2 D3 D6)
  local texts=(
    "Claude Code arbetar obevakat på ditt Claude-abonnemang. Anthropic utgår från vanlig individuell användning, och AI Studio begränsar anropen per fem timmar och per vecka."
    "Codex arbetar obevakat på din ChatGPT-plan, lokalt på din dator. OpenAI beskriver codex exec för automatisering, och AI Studio använder varken CI eller API-nyckel."
    "Antigravity arbetar obevakat via sitt eget oförändrade verktyg. Googles villkor från 1 december 2026 tillåter det, och AI Studio rör aldrig inloggningsnycklarna."
    "Mål som klarar alla kontroller, den oberoende granskningen och produktverifieringen släpps automatiskt till main och taggas. Inget driftsätts och inga riktiga data berörs."
  )
  local i
  for i in 0 1 2 3; do
    if ais mandate show 2>/dev/null | grep -E "^${codes[$i]} " | grep -q OPEN; then
      info "${codes[$i]}. ${texts[$i]}"
      if YES=0 ask "Godkänner du ${codes[$i]}?" y; then
        ais mandate accept "${items[$i]}" >/dev/null && info "${codes[$i]} godkänt"
      else
        info "${codes[$i]} lämnas öppet. Du kan godkänna senare med aistudio mandate accept ${items[$i]}"
      fi
    fi
  done
  if ais mandate show 2>/dev/null | grep -q OPEN; then
    mark decisions manual "minst ett beslut är öppet; se aistudio mandate show"
    return 1
  fi
  mark decisions ok "D1 D2 D3 D6"
}

step_smoke() {
  say "9. Röktest mot de riktiga agenterna"
  if [ "$NO_SMOKE" = 1 ]; then
    mark smoke skipped "--no-smoke"
    return 0
  fi
  local any=0 n
  for n in claude codex gemini; do
    if signed_in "$n"; then any=1; fi
  done
  if [ "$any" = 0 ]; then
    mark smoke manual "kör aistudio smoke när minst en agent är inloggad"
    return 1
  fi
  info "Varje inloggad agent får tre korta uppgifter. Det kostar några få anrop av abonnemanget."
  if ! ask "Köra röktestet nu?" y; then
    mark smoke manual "kör aistudio smoke"
    return 1
  fi
  if ais smoke; then
    mark smoke ok "minst en agent är godkänd för obevakad körning"
    return 0
  fi
  mark smoke manual "ingen agent klarade röktestet; se aistudio doctor och beslut D4 i MANUAL.md"
  return 1
}

step_security() {
  say "10. Negativa säkerhetstester (med ersättningsprogram, inga riktiga hemligheter)"
  if ais security-tests --quiet; then
    mark security ok "alla godkända"
    return 0
  fi
  mark security failed "minst ett säkerhetstest föll; teamet ska inte köras obevakat"
  return 1
}

step_project() {
  [ -n "$PROJECT" ] || return 0
  say "11. Projektet $PROJECT"
  local p
  p="$(cd "$PROJECT" 2>/dev/null && pwd)" || { mark project failed "$PROJECT finns inte"; return 1; }
  if ! git -C "$p" rev-parse HEAD >/dev/null 2>&1; then
    mark project manual "$p behöver vara ett git-förråd med minst en commit"
    return 1
  fi
  case "$p" in
    /mnt/[a-z]/*) warn "Projektet ligger på en Windows-disk. Klona det hellre till ~/ i WSL för fart och rättigheter." ;;
  esac
  local args=(init "$p")
  if [ ! -f "$p/.ai/project.json" ]; then
    if [ -z "$PREPARE_NET" ] && [ "$INTERACTIVE" = 1 ]; then
      info "Beslut D7. Beroenden (npm, pip) installeras i sandlådan innan testerna körs. Själva testerna"
      info "körs alltid utan nät. Rekommendation ja, det låter projekt med beroenden verifieras."
      if ask "Får beroendesteget hämta paket från nätet?" y; then PREPARE_NET=1; fi
    fi
    [ "$PREPARE_NET" = 1 ] && args+=(--prepare-network)
  else
    info "projektlagret finns redan och behålls"
  fi
  # init is idempotent: it keeps existing files and only adds what is missing, such as the trusted baseline
  ais "${args[@]}" || { mark project failed "aistudio init misslyckades"; return 1; }
  ais autostart add "$p" >/dev/null || true
  if ais doctor --project "$p" --binding; then
    mark project ok "$p (registrerat för aistudio run-all)"
    return 0
  fi
  mark project manual "se aistudio doctor --project $p --binding"
  return 1
}

report() {
  say "Sammanfattning"
  ais doctor || true
  {
    echo "AI Studio bootstrap $(date '+%Y-%m-%d %H:%M')"
    cat "$STATE"
  } > "$REPORT"
  local left
  left="$(grep -E '\|(manual|failed)\|' "$STATE" || true)"
  if [ -z "$left" ]; then
    info "Allt är klart."
    info "Ge teamet ett mål      aistudio goal \"...\" --project <projekt>"
    info "Starta teamen           aistudio run-all   (eller aistudio run --project <projekt> --forever)"
    info "Se läget                aistudio status --project <projekt>"
    return 0
  fi
  info "Kvar för dig (kör ./bootstrap.sh igen efteråt, den fortsätter där den slutade)"
  echo "$left" | while IFS='|' read -r step status _when detail; do
    info "- $step ($status) $detail"
  done
  return 1
}

do_status() {
  if [ ! -f "$STATE" ]; then
    echo "Ingen installation påbörjad ($STATE saknas)."
    return 0
  fi
  while IFS='|' read -r step status when detail; do
    printf '%-10s %-8s %s  %s\n' "$step" "$status" "$when" "$detail"
  done < "$STATE"
}

do_uninstall() {
  say "Avinstallation"
  if [ -f "$BIN_DIR/aistudio" ]; then
    if grep -q "AI Studio launcher" "$BIN_DIR/aistudio"; then
      rm -f "$BIN_DIR/aistudio"
      info "tog bort $BIN_DIR/aistudio"
    else
      warn "$BIN_DIR/aistudio tillhör inte AI Studio och lämnas kvar"
    fi
  fi
  if [ -d "$AIS_HOME/engines" ]; then
    rm -rf "$AIS_HOME/engines"
    info "tog bort motorerna i $AIS_HOME/engines"
  fi
  if [ "$PURGE" = 1 ]; then
    if ask "Ta bort allt i $AIS_HOME (inställningar, budgetar, händelseloggar, frågor)?" n; then
      rm -rf "$AIS_HOME"
      info "tog bort $AIS_HOME"
    fi
  else
    rm -f "$STATE"
    info "inställningar och projektens tillstånd finns kvar i $AIS_HOME (ta bort med --uninstall --purge)"
  fi
  info "Projektens .ai-mappar och grenarna dev och main lämnas orörda."
  info "Agentverktygen lämnas kvar. De tas bort med respektive leverantörs instruktioner."
}

# ------------------------------------------------------------------------------------------------ main
case "$ACTION" in
  status) do_status; exit 0 ;;
  uninstall) do_uninstall; exit 0 ;;
esac

echo "AI Studio bootstrap ($(cat "$KIT/VERSION")). Säkert att avbryta och köra igen."
step_system || { report; exit 1; }
step_packages || { report; exit 1; }
step_agents || true
step_engine || { report; exit 1; }
step_sandbox || true
step_billing
step_logins || true
step_decisions || true
step_smoke || true
step_security || true
step_project || true
report
