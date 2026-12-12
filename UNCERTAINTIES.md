# Kvarstående tekniska osäkerheter

Varje punkt anger vad som återstår att visa och vilket steg som visar det. Ett verktyg som faller i sitt prov används endast under uppsikt. Osäkerheterna leder därför till ett säkert stopp.

| Nr | Osäkerhet | Visas av | Om utfallet blir negativt |
|---|---|---|---|
| 1 | Huvudlösa anrop med dina inloggade konton för Claude, Codex och Antigravity är ännu okörda. Flaggorna har godtagits av de riktiga verktygen för Claude och Codex, och felbesked utan inloggning har samma form som adaptrarna läser. Antigravity har inte funnits här. | Röktestet i bootstrap, steg 9 | Verktyget arbetar under uppsikt och teamet använder de övriga |
| 2 | Codex läser filer med skalverktygen avstängda. Läsprovet i röktestet avgör det. | Röktestet | Codex flyttas till granskning i läsläge eller används under uppsikt |
| 3 | Antigravitys lägen accept-edits och plan, dess svarsformat och dess behov av terminal (PTY) bygger på dokumentationen. Inställningen `pty` finns i konfigurationen. | Röktestet och riktiga piloten | Adaptern justeras som ett mål i teamets eget förråd |
| 4 | Ubuntu 24.04 kan begränsa användarnamnrymder via AppArmor, vilket stoppar unshare. | Bootstrap, steg 5 | Podman installeras som sandlåda |
| 5 | Sandlådorna podman och docker och bygget av kontrollbilden är okörda här, där ingen containerdemon fanns. Unshare är provad här på riktigt. | Bootstrap med `--with-podman` och säkerhetstesterna | Unshare används |
| 6 | bootstrap.ps1 är okörd. Här fanns ingen PowerShell, och nedladdning av PowerShell för en syntaxkontroll stoppades av miljöns säkerhetsregler. bootstrap.sh är provad här med upprepade körningar, statusvisning och avinstallation. | Första körningen hos dig | Skriptet kan köras om, och varje steg kan också göras för hand enligt MANUAL.md |
| 7 | Leverantörernas installerare kan lägga till en PATH-rad i din skalprofil. Bootstrap sätter `~/.local/bin` i PATH före installationen, vilket gör raden onödig för Codex. Övriga installerares beteende är okänt. | Första installationen | Raden är ofarlig och kan tas bort |
| 8 | Villkoren har gråzoner. Anthropic utgår från vanlig, individuell användning. OpenAI rekommenderar API-nycklar för delad CI. Google tillåter huvudlös körning av det oförändrade verktyget. | Dina beslut D1 till D3 | Verktyget lämnas utanför obevakad körning |
| 9 | Återstående abonnemangskapacitet går inte att läsa exakt. Motorn räknar anrop och sekunder med fasta tak och visar tokenantal enbart när verktyget rapporterar dem. | Löpande körstatistik i `aistudio memory stats` | Taken sänks i konfigurationen |
| 10 | Beroendesteget med nät låter pakethanterare köra kod i sandlådan. npm körs utan installationsskript. pip kan bygga paket från källkod. Sandlådan saknar inloggningar och hemkatalog. | Beslut D7 | Steget körs utan nät och beroenden förs in på annat sätt |
| 11 | Produktverifieringen av webbgränssnitt saknar Playwright i version 0.1. Produktflöden körs som kommandon. | Första punkten i teamets backlogg | Flödena prövas via kommandon tills dess |
| 12 | Autostarten öppnar ett minimerat konsolfönster för WSL. Hur länge WSL hålls vid liv beror på att det fönstret lever. | Första inloggningen efter installationen | Teamet startas med `aistudio run-all` i en terminal |
| 13 | Verifierade mönster i organisationsminnet saknas ännu. Formatet och kontrollen finns, och teamet fyller på genom mål i sitt eget förråd. | Självbyggande steg 5 | Minnet består tills vidare av observationer, statistik och regler |

## Det som är visat här

Motorns kärna är provad i den här miljön. Det gäller 39 regressionstester, 11 negativa säkerhetstester, de fem pilotscenarierna med ersättningsprogram för agenterna, installation, uppdatering, policyspärr och återställning av motorn, överlämningen till teamets eget förråd med en grind som läser trädet, samt bootstrap.sh från början till slut. Sandlådan med Linux-namnrymder är provad med riktiga namnrymder.
