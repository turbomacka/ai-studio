# Implementeringsplan med automatiska grindar

Planen tar AI Studio från installation till ett team som utvecklar ekonomiassistenten och sin egen motor. Varje steg har en grind som kontrolleras av ett kommando. Ett steg räknas som klart när grinden är grön. Din aktiva tid per steg står i sista kolumnen. MANUAL.md beskriver varje manuellt moment.

| Steg | Vad som händer | Automatisk grind | Din tid |
|---|---|---|---|
| 0 Installation | `bootstrap.ps1` slår på WSL2, installerar Ubuntu 24.04, kopierar kitet och kör `bootstrap.sh`, som installerar motor, sandlåda och agentverktyg | `aistudio doctor` utan FAIL och `aistudio security-tests` med 11 av 11 godkända | 15 min |
| 1 Inloggning och beslut | Du loggar in i de tre verktygen och fattar besluten D1 till D3 och D6 | `aistudio smoke` godkänner minst två leverantörer för obevakad körning och `aistudio mandate show` visar besluten | 15 min |
| 2 Riktig pilot | Teamet bygger pilotappens fem scenarier med dina inloggade verktyg | `aistudio pilot --real` ger 5 av 5 klara scenarier, endast verifierade versioner på dev och main och en DECISION.md som rekommenderar drift | 0 min, cirka 40 anrop |
| 3 Projektet | Ekonomiassistenten klonas in i WSL och får projektlagret | `aistudio doctor --project` visar att grinden läser trädet (BOUND) och utgångsgrinden godkänner dev | 20 min |
| 4 Första målet | Du skriver vision och krav och lägger det första målet | Målet släpps till main efter oberoende granskning och produktverifiering | 15 min |
| 5 Självbyggande | `aistudio handover` ger teamet AI Studios eget förråd och backloggen nedan | Varje ny motorversion klarar hela regressionssviten i sandlådan och aktiveras från en taggad version | 2 min per aktivering |

## Grindar som gäller hela tiden

* Varje commit som når dev eller main har verifierats i sandlådan med skyddade tester från planlåset.
* Varje uppgift på nivån professional granskas av en annan leverantör än byggaren. Nivån critical får dessutom oberoende tester.
* Varje mål produktverifieras av en leverantör som varken byggde eller ledde målet.
* Budgeten för uppgift, mål, projektdag och verktygsfönster stoppar arbetet och ger dig en fråga när den tar slut.
* En agent som ändrar skyddade filer, instruktionsfiler eller motorn återställs och registreras som incident.

## Överlämningspunkten

Överlämningen sker när steg 2 är grönt. Då kör du

```
aistudio handover ~/ai-studio-dev --goal "Lägg till Playwright i kontrollbilden för produktverifiering av webbflöden"
```

Kommandot skapar teamets eget förråd i `~/ai-studio-dev` från kitet, lägger projektlagret och registrerar förrådet hos `aistudio run-all`. Kitmappen `~/ai-studio-kit` förblir installationens kopia och skrivs om varje gång bootstrap körs. Från och med överlämningen äger teamet backloggen och utvecklar AI Studio i sitt eget förråd. Teamets ändringar når den körande motorn genom två skydd. Hela regressionssviten, säkerhetstesterna inräknade, körs i sandlådan innan en version släpps till main. Därefter aktiverar du den släppta versionen med `aistudio activate ~/ai-studio-dev`. En version som ändrar säkerhetspolicyn kräver flaggan `--approve-policy`. `aistudio run-all` byter till den nya motorn när pågående steg är klart, och `aistudio rollback` går tillbaka på en sekund.

## Backlogg för teamet, i prioritetsordning

1. Playwright och skärmbilder i kontrollbilden, så att produktverifieringen kan pröva webbflöden visuellt.
2. Cache för beroenden per låsfil, så att verifieringen går snabbare.
3. Relevanta verifierade mönster som referens i byggprompten.
4. Veckosammanfattning med körstatistik till INBOX.md och ntfy.
5. Högre resonemangsnivå för uppgifter på nivån critical.
6. Parallella byggare inom ett mål för oberoende uppgifter.
7. Spegling av verifieringen i GitHub Actions för projekt som har en fjärrkopia.
8. Kostnad per mål i de fall där verktygen rapporterar tokenförbrukning.

Varje punkt läggs som ett mål med `aistudio goal` i AI Studios förråd. Teamet planerar, bygger, granskar och släpper den som vilket mål som helst.

## Status per funktion

README.md innehåller tabellen över vad som är implementerat, vad som är provat med ersättningsprogram och vad som är verifierat med riktiga verktyg. UNCERTAINTIES.md beskriver vad som återstår att visa och vilket steg som visar det.
