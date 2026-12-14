# Arkitekturdelta för AI Studio 0.1

Dokumentet beskriver vad den byggda versionen preciserar eller tillför i förhållande till den godkända syntesen. Allt övrigt följer syntesen.

## Beslut fattade inom mandatet

1. **Motor.** AI Studio bygger vidare på teamkit. Orkestra underkändes i förkontrollen på sex obligatoriska krav efter en statisk granskning. Tre av dess idéer används och anges i NOTICE.
2. **Agenterna kör aldrig kod.** Claude körs i läget `--restricted` med enbart filverktyg. Codex körs med skalverktygen avstängda. Antigravity körs i lägena accept-edits och plan. All kod körs i kontrollsandlådan.
3. **Kontrollsandlåda i tre nivåer.** Podman, Docker eller Linux-namnrymder via unshare. Hemkatalogen, /run, /mnt och de temporära katalogerna döljs, nätet är avstängt och miljön är tom. Saknas sandlåda vägrar motorn obevakad körning.
4. **Betrodd verifiering.** Kandidaten hämtas som exakt commit med git archive. Skyddade filer och verifieringskommandon hämtas från målets planlås, som utgör den versionslåsta referensen. Grenen dev får förtroende genom verifiering av varje enskild commit.
5. **Beroenden.** Ett separat förberedelsesteg installerar projektets beroenden i sandlådan före kontrollerna och använder kandidatens egna låsfiler. Steget får nät när projektet anger det (beslut D7). Kontrollerna körs alltid utan nät.
6. **Utgångsgrind.** Innan ett mål planeras verifieras dev mot den betrodda referensen. Ett trasigt utgångsläge ger en fråga till dig och kostar inga agentanrop.
7. **Tillstånd och budget.** Varje projekt har en SQLite-databas utanför förrådet. En gemensam liggare på användarnivå håller kvoter, körstatistik och observationer. Anrop debiteras i förväg, avbrutna anrop återbetalas aldrig och omplanering använder målets ursprungliga budget.
8. **Motorns skydd.** Motorn installeras som zipapp med manifest och körs med `python3 -I`. En ändrad motor stoppar körningen. Nya versioner aktiveras enbart från en släppt och taggad version, och en ändrad säkerhetspolicy kräver ditt godkännande. `aistudio rollback` återställer föregående version.
9. **Uppdaterade agentverktyg.** När ett agentverktyg har bytt version kör motorn isoleringsproven på nytt innan verktyget arbetar obevakat.
10. **Mandat.** Besluten D1 till D3 och D6 registreras uttryckligen med `aistudio mandate`. Ett agentverktyg arbetar obevakat först när ditt beslut finns registrerat. Utan D6 väntar varje släpp på ditt svar.
11. **Drift.** `aistudio run-all` håller teamen igång, startar om dem efter krascher och byter till en nyaktiverad motor när pågående steg är klart. I Windows startar en genväg i Autostart-mappen den vid inloggning.
12. **Windows.** WSL2 med Ubuntu 24.04. Sandlådan byggs med unshare eller podman inuti WSL, vilket håller Docker-socketen utanför. Docker Desktop är valfritt.
13. **Organisationsminne.** Observationer och körstatistik registreras automatiskt i liggaren och når aldrig en prompt. Verifierade mönster följer med motorn och granskas av testsviten. Bindande regler ligger i motorn och ändras genom en ny version.

## Avgränsningar i version 0.1

* Produktflöden körs som kommandon i sandlådan. Playwright och visuell granskning står först i teamets backlogg.
* Varje projekt arbetar med en uppgift i taget. Flera projekt kan arbeta samtidigt.
* Beroenden installeras på nytt vid varje verifiering. En cache per låsfil står i backloggen.

## Tillägg i version 1.2.4
* **Rådgivare — säker kvothantering och ocommittad-notis:** Lagar `r.reset` (ersätter `r.reset_at`) så kvotgränser registreras i liggaren med graciös fallback i `auto`-läge. Visar enbart antal ocommittade lokala ändringar (`--no-optional-locks`, exponerar aldrig ospårade filnamn).
* **CLI-säkerhet för prompter:** `aistudio ask` och `aistudio chat` stöder `--stdin` samt `-` så prompter med flaggor, `->` och kodblock aldrig krockar med `argparse`.
* **Atomisk parkering & återaktivering av mål:** `store.goal_park` / `store.goal_unpark` med `BEGIN IMMEDIATE` CAS-transaktion (`409 Conflict` på `active`/`done`/stängda frågor), automatisk stängning av öppna icke-release-frågor (D6 releasefrågor bevaras alltid), CLI `aistudio park`/`unpark` samt Web UI `/api/goal/park` och `/api/goal/unpark`.

## Tillägg i version 1.3.0
* **UI-kvalitetsmotor (Light + Dark WCAG AA & CSP):** `product_check.ui` kontrollerar nu både ljust och mörkt läge (`color_schemes: ["light", "dark"]`), beräknar WCAG 2.1-kontrast (exkl. `disabled`, `sr-only` och gradienter, valfri `strict_contrast`), och fångar `securitypolicyviolation` via `page.addInitScript` före sidladdning med sanerade utdrag mot prompt-injection.
* **Heuristisk sandlåde-preflight:** Skrivskyddad, negationsmedveten kontroll av `.ai/VISION.md` och `.ai/requirements/*.md` i `next`, Rådgivaren och Web UI som varnar för Docker-in-Docker, live-nät i tester och handincheckade körbevis.
* **Selektiva arkitekturmönster i `memory/patterns/`:** Lade till verifierade, storleksbegränsade mönster `ai-app-architecture.md` (Observe-Result-Then-Reply, State-First, typade verktygsscheman, två-motor-arkitektur & bokföringsinvarianter) och `adversarial-qa.md` (semantisk riktningsinversion, exekverbara regelexempel, oberoende fullständighetsgrind och frysta blinda holdout-prov).

## Tillägg i version 1.3.1
* **Trådsäker parallell 2-modellsgranskning (`review.reviewers: 2`):** Opt-in via `.ai/project.json` eller Web UI (`POST /api/review/config` med betrodd baslinje). Varje granskare får en egen skrivskyddad git-snapshot; arbetstrådar anropar enbart `ad.invoke(...)` medan alla SQLite-/liggarskrivningar sker sekventiellt i huvudtråden efter `join` i deterministisk ordning. Blockerare taggas `[<agent>]`, `CHANGES` vinner och graciös fallback till 1 granskare + `review_degraded` sker vid kvot/timeout.
