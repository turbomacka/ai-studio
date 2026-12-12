# Manuell checklista

Här står allt du behöver göra själv. Skripten sköter resten och fortsätter där de slutade om något avbryts. Den aktiva tiden blir ungefär en timme, fördelad på två tillfällen eftersom Windows behöver en omstart när WSL slås på. Därefter räcker ungefär en kvart i veckan för att svara på teamets frågor.

## Installation

| Nr | Moment | Därför behövs du | Aktiv tid |
|---|---|---|---|
| 1 | Packa upp kitet till `C:\ai-studio` | Filen kommer från dig | 2 min |
| 2 | Öppna PowerShell och kör `powershell -ExecutionPolicy Bypass -File C:\ai-studio\bootstrap.ps1` | Windows startar skript först på ditt initiativ | 1 min |
| 3 | Godkänn UAC-frågan när WSL slås på | WSL kräver administratörsrätt en gång | 1 min |
| 4 | Starta om datorn och kör samma kommando igen | WSL aktiveras vid omstart | 3 min |
| 5 | Välj användarnamn och lösenord när Ubuntu frågar och skriv sedan `exit` | Kontot i Ubuntu är ditt eget | 2 min |
| 6 | Skriv ditt Ubuntu-lösenord när paket installeras | Paketinstallation kräver sudo | 1 min |
| 7 | Svara ja när skriptet erbjuder att installera Claude Code, Codex och Antigravity | Varje verktyg installeras med leverantörens egen installerare | 1 min |
| 8 | Logga in i Claude med ditt abonnemang | Inloggning sker alltid personligen | 2 min |
| 9 | Logga in i Codex med koden som visas | Samma skäl | 2 min |
| 10 | Logga in i Antigravity med ditt Google-konto och avsluta med `/quit` | Samma skäl | 3 min |
| 11 | Fatta besluten D1 till D3 och D6 nedan när skriptet frågar | Besluten gäller dina abonnemang och ditt mandat | 10 min |
| 12 | Godkänn röktestet | Det använder några anrop av dina abonnemang | 1 min |

Skriptet visar en sammanfattning med det som återstår. Kör samma kommando igen när du har åtgärdat något. Färdiga steg kontrolleras och hoppas över.

## Riktig pilot och första projekt

| Nr | Moment | Därför behövs du | Aktiv tid |
|---|---|---|---|
| 13 | Öppna Ubuntu och kör `aistudio pilot --real`, läs sedan `pilot-results/DECISION.md` | Piloten använder dina abonnemang, cirka 40 anrop | 5 min |
| 14 | Klona ekonomiassistenten till `~/projekt/ekonomiassistent` i Ubuntu | Förrådet och dess åtkomst är dina | 5 min |
| 15 | Kör `bootstrap.ps1 -Project ~/projekt/ekonomiassistent -AutoStart` och svara på beslut D7 | Projektet och autostarten väljer du | 2 min |
| 16 | Skriv vision i `.ai/VISION.md` och krav i `.ai/requirements/` och checka in dem | Produktens syfte och krav är produktägarens | 20 min |
| 17 | Lägg första målet med `aistudio goal "..." --project ~/projekt/ekonomiassistent` | Målen kommer från dig | 1 min |

Teamet tar därefter över. Kraven i `.ai/requirements/` är skyddade, så agenterna kan läsa dem och aldrig skriva om dem.

## Dina beslut

Rekommendationerna är förifyllda i frågorna. Besluten registreras med `aistudio mandate` och visas med `aistudio mandate show`. Tystnad räknas aldrig som ett beslut.

**D1 Claude Code arbetar obevakat på ditt Claude-abonnemang.** Anthropic anger att abonnemangens användningsgränser utgår från vanlig, individuell användning av Claude Code. AI Studio kör det oförändrade verktyget på din egen dator med din egen inloggning och begränsar anropen till 40 per fem timmar och 400 per vecka. Rekommendation ja. Väljer du nej arbetar teamet med de andra två.

**D2 Codex arbetar obevakat på din ChatGPT-plan.** OpenAI beskriver `codex exec` för skript och automatisering och rekommenderar API-nycklar för delade CI-miljöer. AI Studio kör Codex lokalt på din dator och använder ingen API-nyckel. Rekommendation ja.

**D3 Antigravity arbetar obevakat via sitt eget verktyg.** Googles villkor från 1 december 2026 tillåter att det oförändrade verktyget körs i huvudlöst läge eller som underagent till ett annat verktyg, och de förbjuder att dess inloggningsnycklar används i annan programvara. AI Studio startar enbart `agy` och rör aldrig nycklarna. Rekommendation ja.

**D4 Säkerhetsundantag.** Ett verktyg som faller i isoleringsproven arbetar endast under din uppsikt. Rekommendation inga undantag.

**D5 Budgettak.** Standardvärdena är 12 anrop per uppgift, 60 per mål, 200 per projekt och dag samt 40 per verktyg och fem timmar. När ett tak nås får du en fråga och arbetet väntar. Rekommendation standardvärdena. Taken ändras i `~/.aistudio/config.json`.

**D6 Automatiskt släpp till main.** Mål som klarat alla kontroller, den oberoende granskningen och produktverifieringen förs till main och taggas. Driftsättning och riktiga data omfattas aldrig. Rekommendation ja. Väljer du nej får du en fråga vid varje släpp.

**D7 Nät i beroendesteget.** Projektets beroenden installeras i sandlådan innan kontrollerna körs. Med nät hämtas paketen från de vanliga registren. Sandlådan saknar dina inloggningar och din hemkatalog, och npm körs med installationsskript avstängda. Kontrollerna körs alltid utan nät. Rekommendation ja.

**D8 Start vid inloggning.** Flaggan `-AutoStart` lägger en genväg i Autostart-mappen som startar teamen minimerat. Rekommendation ja.

## Vardag

```
aistudio goal "Beskriv vad du vill ha" --project ~/projekt/ekonomiassistent
aistudio status --project ~/projekt/ekonomiassistent
aistudio answer Q-003 --accept --project ~/projekt/ekonomiassistent
aistudio memory stats
```

Frågorna samlas också i `~/.aistudio/projects/<id>/INBOX.md`. Vill du få dem som pushnotiser i mobilen lägger du en rad i `~/.aistudio/config.json`, till exempel `"notify": "curl -s -d {message} https://ntfy.sh/ditt-eget-amne"`.

## Felsökning

**Ubuntu startar som root.** Skapa en vanlig användare och gör den till standard.

```
wsl -d Ubuntu-24.04 -u root adduser marcus
wsl -d Ubuntu-24.04 -u root usermod -aG sudo marcus
wsl -d Ubuntu-24.04 -u root sh -c "printf '[user]\ndefault=marcus\n' >> /etc/wsl.conf"
wsl --terminate Ubuntu-24.04
```

**Ingen kontrollsandlåda.** Kör `~/ai-studio-kit/bootstrap.sh --with-podman` i Ubuntu. Podman blir då sandlåda.

**Ett verktyg klarar inte röktestet.** `aistudio doctor` visar vilket prov som föll. Verktyget arbetar då endast under uppsikt och teamet använder de övriga.

**Teamet ska pausa.** `aistudio stop --project ~/projekt/ekonomiassistent` avslutar efter pågående steg. Teamet startar igen vid nästa inloggning.

**En ny motorversion beter sig fel.** `aistudio rollback` återställer föregående version.

**Allt ska bort.** `powershell -ExecutionPolicy Bypass -File C:\ai-studio\bootstrap.ps1 -Uninstall` tar bort motorn och autostarten. WSL, Ubuntu, agentverktygen och dina projekt finns kvar.

**Läget efter ett avbrott.** `bootstrap.ps1 -Status` i Windows eller `~/ai-studio-kit/bootstrap.sh --status` i Ubuntu visar vilka steg som är klara.
