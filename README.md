# AI Studio 0.1

AI Studio låter Claude, Codex och Gemini (via Antigravity) arbeta som ett utvecklingsteam med dig som produktägare. En deterministisk dirigent planerar, fördelar arbetet efter risk, låter en annan leverantör granska, kör varje kontroll i en isolerad sandlåda och släpper endast verifierade versioner. Teamet sköter projektledningen och frågar dig när ett beslut kräver produktägaren.

## Kom igång

1. Packa upp kitet till `C:\ai-studio`.
2. Kör `powershell -ExecutionPolicy Bypass -File C:\ai-studio\bootstrap.ps1` och följ frågorna. Skriptet kan köras om när som helst.
3. Följ MANUAL.md. Den listar varje moment som kräver dig och hur lång tid det tar.

I Linux startar du direkt med `./bootstrap.sh`.

## Dokument

| Fil | Innehåll |
|---|---|
| MANUAL.md | Dina moment med tidsåtgång, dina beslut D1 till D8, vardag och felsökning |
| PLAN.md | Stegen med automatiska grindar, överlämningspunkten och teamets backlogg |
| DELTA.md | Vad den byggda versionen preciserar i förhållande till den godkända syntesen |
| UNCERTAINTIES.md | Det som återstår att visa och vilket steg som visar det |
| pilot-results/DECISION.md | Maskingenererat motorbeslut från förkontrollen och piloten |
| NOTICE | Upphov och de idéer som kommer från Orkestra |

## Viktigaste kommandona

```
aistudio doctor                         diagnos av miljö, verktyg, sandlåda och beslut
aistudio mandate show                   dina beslut D1 till D3 och D6
aistudio goal "..." --project P         lägg ett mål
aistudio run-all                        håll alla registrerade team igång
aistudio status --project P             läget och det som väntar på dig
aistudio answer Q-001 --accept          svara på en fråga
aistudio memory stats                   körstatistik per verktyg och roll
aistudio handover ~/ai-studio-dev       låt teamet utveckla AI Studio självt
aistudio activate ~/ai-studio-dev       aktivera teamets senast släppta version
aistudio rollback                       gå tillbaka till föregående motor
```

## Status per funktion

Tre nivåer används. **Verifierad** betyder körd här med riktiga program. **Ersättningsprogram** betyder körd här med programmet `tests/fakeagent.py` i agenternas ställe. **Implementerad** betyder skriven och granskad, ännu okörd.

| Funktion | Status |
|---|---|
| Installation i Ubuntu och WSL med `bootstrap.sh` | Verifierad i Ubuntu 24.04, med omkörning, statusvisning och avinstallation |
| Installation i Windows med `bootstrap.ps1` | Implementerad |
| Motorns installation, uppdatering, policyspärr och återställning | Verifierad |
| Diagnos med `aistudio doctor` | Verifierad |
| Kontrollsandlåda med Linux-namnrymder | Verifierad med riktiga namnrymder, dold hemkatalog och avstängt nät |
| Kontrollsandlåda med podman eller docker | Implementerad |
| Betrodd verifiering med skyddade filer från planlåset och beroendesteg | Verifierad med riktig git och sandlåda |
| Kontroll att grinden läser trädet | Verifierad |
| Dirigentens flöde med plan, bygge, granskning, tester, skiljedom, produktverifiering och släpp | Ersättningsprogram, fem pilotscenarier |
| Budget, återhämtning efter avbrott och kvotpauser | Ersättningsprogram, körningen avbryts mitt i ett anrop och återupptas |
| Negativa säkerhetstester, 11 stycken | Ersättningsprogram, sandlådedelen med riktiga namnrymder |
| Adapter för Claude Code | Flaggor och felbesked verifierade mot claude 2.1.341 utan inloggning |
| Adapter för Codex | Flaggor verifierade mot codex-cli 0.175.0 utan inloggning |
| Adapter för Antigravity | Implementerad efter dokumentationen |
| Röktest och ny prövning efter versionsbyte | Ersättningsprogram |
| Förkontroll av Orkestra och AI Studio | Verifierad, statisk granskning av Orkestra |
| Pilot med ersättningsprogram | Verifierad, 5 av 5 scenarier |
| Pilot med dina inloggade verktyg | Implementerad |
| Mandat och släpp som väntar på beslut D6 | Ersättningsprogram |
| Organisationsminne med observationer, statistik, mönster och regler | Ersättningsprogram |
| Drift med `aistudio run-all`, omstart och motorbyte | Ersättningsprogram |
| Överlämning till teamets eget förråd och aktivering av taggade versioner | Verifierad |
| Autostart i Windows | Implementerad |

Regressionssviten har 39 tester och körs med `aistudio selftest`. Samma svit körs i sandlådan för varje ny version som teamet bygger av AI Studio.
