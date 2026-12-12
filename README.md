# AI Studio 1.1.0

**AI Studio** är en lokal, deterministisk orkestreringsmotor i ren Python (utan externa beroenden) som låter flera AI-kodagenter arbeta tillsammans som ett självgående utvecklingsteam på dina befintliga abonnemang – **Claude Code**, **OpenAI Codex**, **Google Antigravity (Gemini)** samt valfria lokala modeller via **Ollama / LM Studio**.

En modell planerar, en annan granskar planen, en bygger, och en annan leverantör granskar koden, skriver oberoende tester och kontrollerar slutresultatet visuellt med Playwright. **Agenterna får aldrig köra kommandon själva** – all kod och alla tester körs i en separat, nätverkslös Podman-sandlåda med hårda budget-, diff- och säkerhetsspärrar.

---

## Vad du får i 1.1.0

- **Webbgränssnitt (`aistudio ui`):** Modernt lokalt gränssnitt (ljust & mörkt läge, inbäddad HTML/CSS/JS utan externa CDN-anrop) med översikt, inkorg för mänskliga beslut, rollhantering, skrivskyddad rådgivarchatt och 1-klicks **Provkör appen**.
- **Live-status & realtidsresonemang:** Lugn pulsanimering, aktiv "Just nu"-rad för parallella agenter och ihopfällbar *Live-resonemang*-panel via SSE – 0 extra tokens och 0 ms fördröjning.
- **Projektpärm & kod-diff:** Redigera `.ai/VISION.md`, `.ai/requirements/REQ.md` och känsliga filer direkt i UI:t (med versionslåsning för teamet), granska skrivskyddade röda/gröna kod-diffar per uppgift och öppna projekt direkt i VS Code.
- **Sömlös GitHub-koppling:** Importera lokala projekt eller klona från GitHub, 1-klicks OAuth-inloggning via `gh`, tvåstegs förkontroll (hemlighetsskanning + filstorlekskontroll före första push), valfri auto-backup av `dev` (mandat D9) och 1-klicks Pull Requests.
- **Visuell UX-verifiering & idémotor:** Valfri Playwright-kontroll i datorvy (`1440×900`) och mobilvy (`390×844`) i nätverkslös sandlåda, inbyggd skandinavisk UX-standard (`memory/patterns/design-ux.md`) samt skrivskyddad idémotor (`aistudio ideate`).
- **Säker mobilåtkomst via Tailscale + pushnotiser:** Styr AI Studio och provkör byggda webbappar från mobilen över ditt privata krypterade Tailscale-nätverk (`--allow-host *.ts.net`, servern binder alltid enbart till `127.0.0.1`), plus valfria pushnotiser via `ntfy.sh`.

---

## Hur många AI-modeller behöver jag?

AI Studio bygger på **oberoende granskning från en annan leverantör**. Du kan välja fritt bland dina egna abonnemang och/eller lokala modeller:

| Upplägg | Stöd | Så fungerar det i praktiken |
|---|---|---|
| **3 AI** *(Claude + Codex + Gemini)* | **Full effekt** | Full arbetsfördelning, oberoende plan- och kodgranskning, oberoende `Critical`-tester, **3:e modell som skiljedomare** vid tvister, rollförhandling och snabbare parallell körning. |
| **2 AI** *(t.ex. Claude + Codex)* | **Fungerar utmärkt direkt** | Hela bygg-, test- och granskningsflödet fungerar fullt ut. Vid en tvist utan 3:e skiljedomare står granskarens `BLOCKER` kvar (fail-closed) tills byggaren rättar. |
| **1 betalabonnemang + lokal Ollama** | **Fungerar för vanliga projekt** | Para ditt enda molnabonnemang med en gratis lokal modell (Ollama / LM Studio) som 2:a agent. *(Obs: experimentell lokal modell tillåts aldrig ensam godkänna `Critical`-filer.)* |
| **Endast 1 AI** | **Endast rådgivare / analys** | `aistudio chat`, `aistudio audit`, `aistudio ideate` och Web UI fungerar, men själva byggloopen (`aistudio run`) kräver minst 2 godkända agenter för oberoende granskning. |

---

## Snabbstart

### Förutsättningar
- **Windows 10/11** (med WSL2 – `bootstrap.ps1` hjälper dig installera Ubuntu 24.04) **eller Linux** (t.ex. Ubuntu 24.04).
- **Python 3.10+** och **Git**.
- Minst **2 AI-agenter** (t.ex. abonnemang på Claude Code och OpenAI Codex, eller 1 abonnemang + lokal Ollama). Inga API-nycklar krävs – agenterna körs på dina vanliga inloggade konton och miljövariabler som `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` rensas automatiskt för att undvika oavsiktlig API-debitering.

### Steg 1: Klona och installera

**Windows (PowerShell):**
```powershell
git clone https://github.com/turbomacka/ai-studio.git
cd ai-studio
powershell -ExecutionPolicy Bypass -File .\bootstrap.ps1 -WithPodman
```

**Linux / direkt i WSL2 (Ubuntu 24.04):**
```bash
git clone https://github.com/turbomacka/ai-studio.git
cd ai-studio
./bootstrap.sh --with-podman
```

> **Varför `--with-podman` / `-WithPodman`?** Ubuntu 24.04 spärrar som standard oprivilegierade användarnamnrymder med AppArmor. Med Podman får kontrollsandlådan full isolering direkt (dold hemkatalog, `/mnt`, `/run`, noll nät under tester).

### Steg 2: Logga in på dina AI-agenter och godkänn mandat
Skriptet hjälper dig installera och logga in i varje CLI med ditt eget konto. Du kan också köra röktest och ge mandat manuellt när som helst i Ubuntu/Linux-terminalen:

```bash
aistudio smoke                              # isoleringsprov mot dina installerade agenter
aistudio mandate accept claude codex        # godkänn de agenter du vill använda (t.ex. även gemini)
aistudio doctor                             # verifiera miljö, sandlåda och agenter
```

Vill du istället koppla in en **lokal modell (Ollama / LM Studio)**:
```bash
aistudio local enable --url http://127.0.0.1:11434/v1 --model qwen2.5-coder:14b
aistudio mandate accept local
aistudio smoke --agents local
```

### Steg 3: Öppna webbgränssnittet och kör!
```bash
aistudio ui
```
Öppna `http://127.0.0.1:8765/` i webbläsaren. Därifrån kan du:
- **Skapa nytt projekt från en enda prompt** (*Nytt → Nytt projekt*), eller **Importera** ett befintligt projekt från datorn eller GitHub.
- Fyll i **Projektpärmen** (Vision & krav) och klicka **Starta teamet**.
- Följa teamets arbete i realtid och godkänna färdiga releaser i **Inkorgen**.

*(Föredrar du terminalen? Kör t.ex. `aistudio spark ~/projekt/min-app "Bygg en modern todo-app..." --ui --run`.)*

---

## Mobilåtkomst via Tailscale (valfritt)

Vill du följa bygget, godkänna beslut och provköra webbappar från mobilen utan att öppna någon port mot internet?

1. Installera [Tailscale](https://tailscale.com/) på datorn (WSL2/Linux) och på mobilen.
2. Exponera den lokala porten privat till ditt eget Tailscale-nätverk:
   ```bash
   tailscale serve --bg 8765
   ```
3. Klicka på **Mobilåtkomst** i sidomenyn i `aistudio ui`, spara din `*.ts.net`-adress (tar effekt direkt utan omstart) och öppna adressen i mobilen. Vill du även ha pushnotiser när teamet behöver beslut, ange ett eget hemligt ämnesnamn för **ntfy** i samma dialog.

---

## Säkerhetsmodell i korthet

- **Agenter kör aldrig kod:** Claude körs i `--restricted` (endast filverktyg), Codex med skalverktyg avstängda (`--disable shell_tool`, `--disable unified_exec`) plus en strikt skrivskyddad stdio-MCP-server (`_mcp-ro`) låst till arbetskatalogen, och Gemini/Antigravity i `accept-edits`/`plan`.
- **Nätverkslös kontrollsandlåda:** All verifiering och testning körs på en ren `git archive`-export inuti Podman/Docker/`unshare` utan nätverk, med dold hemkatalog, dolda tokens och `npm_config_ignore_scripts=true`.
- **Betrodd baslinje & skyddade filer:** Kontrakt, säkerhetspolicy, referenstester (`tests/golden/`), `.github/**` och motorns egen zipapp (`MANIFEST.json`) är skyddade. Agentändringar i skuggfiler (`.claude/`, `.codex/`, `.gemini/`, `AGENTS.override.md`) återställs och loggas automatiskt.
- **Tystnad ger aldrig mandat:** Uttryckliga mandat krävs för varje leverantör (D1–D3, D10), automatisk release till `main` (D6) och GitHub auto-backup av `dev` (D9).
- **Hierarkisk förskottsdebiterad budget:** Hårda tids- och anropstak per uppgift, mål, projektdag och 5h/7d-fönster som överlever omplanering.

Verifiera hela säkerhetssviten själv när som helst:
```bash
aistudio security-tests
aistudio selftest
```

---

## Viktigaste kommandona

| Kommando | Beskrivning |
|---|---|
| `aistudio ui` | Starta det lokala webbgränssnittet (`127.0.0.1:8765`) |
| `aistudio spark <mapp> "<prompt>" --ui` | Skapa ett nytt projekt från en enda prompt (valfritt `--run`) |
| `aistudio evolve "<prompt>" --project P` | Lägg till nytt mål i befintligt projekt och starta teamet |
| `aistudio audit --project P` | Skrivskyddad kod-/säkerhets-/UX-granskning av ett projekt |
| `aistudio ideate --project P` | Skrivskyddad idémotor som föreslår 2–3 nästa steg i `INBOX.md` |
| `aistudio chat --project P` | Skrivskyddad rådgivarchatt om projektet eller AI Studio |
| `aistudio roles show \| set \| mode \| model` | Visa/ändra rollfördelning, förhandlingsläge eller modellprofiler |
| `aistudio github status \| connect \| push \| pr` | Hantera säker GitHub-koppling och Pull Requests |
| `aistudio doctor` | Diagnos av miljö, sandlåda, motorintegritet, agenter och mandat |
| `aistudio security-tests` | Kör de 11 negativa säkerhetstesterna i riktig sandlåda |
| `aistudio activate <kit>` / `aistudio rollback` | Bygg, testa och aktivera ny motorversion (eller backa säkert) |

## Övrig dokumentation

- [MANUAL.md](MANUAL.md) – Detaljerad steg-för-steg-guide, beslut D1–D8 och felsökning.
- [PLAN.md](PLAN.md) – Arkitekturplan och granskningsgrindar.
- [DELTA.md](DELTA.md) & [UNCERTAINTIES.md](UNCERTAINTIES.md) – Preciseringar och kända begränsningar.
- [NOTICE](NOTICE) – Upphov och erkännanden.
