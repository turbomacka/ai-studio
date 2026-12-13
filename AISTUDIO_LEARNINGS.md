# AI Studio – Lärdomar & Förbättringsidéer från skarpt bygge

Denna fil samlar konkreta lärdomar, buggar, friktionspunkter och förbättringsförslag till framtida versioner av **AI Studio**, fångade under det skarpa hybridbygget av **Ekonomiassistenten V1** (Antigravity + Claude + Codex + Gemini).

---

## 1. Upptäckta buggar i AI Studio `1.2.3` (snabba fixar till `1.2.4`)

### 1.1 `AttributeError: 'AgentResult' object has no attribute 'reset_at'` i `aistudio/advisor.py:819`
- **När det hände:** När Codex slog i en kvotspärr under `aistudio ask --agent codex` kraschade `advisor.py:819` med `AttributeError` i stället för att returnera ett snyggt kvotmeddelande / växla agent.
- **Orsak:** `AgentResult` använder attributet `reset` (inte `reset_at`).
- **Fix för AI Studio `1.2.4`:** Byt `res.reset_at` → `res.reset` i `advisor.py` och lägg till ett enhetstest för kvotfel i `aistudio ask`.

### 1.2 `aistudio ask` misstolkar bindestreck/pilar (`->`) i prompttext som CLI-flaggor
- **När det hände:** En prompt innehållande `dec 2026 -> mars 2027` fick `argparse` att kasta `unrecognized arguments: -> ...` tills `--` lades in före meddelandet.
- **Fix för AI Studio `1.2.4`:** Stöd `--stdin` / `-` för `aistudio ask` (och dokumentera `--`), så långa/fler-radiga prompter aldrig krockar med `argparse`.

---

## 2. Arbetsflöde & Arkitekturlärdomar (högt värde för alla framtida projekt)

### 2.1 Oberoende multi-modell-granskning + separat korpus är AI Studios största superkraft
- **Vad som hände:** När Claude och Codex granskade vårt första utkast till `kunskap/handelser-firma-2026.json` hittade de oberoende av varandra riktiga svenska bokföringsfel (NE-rutor B4/B16/R4/R8/R10, livsmedelsmoms 6 % fr.o.m. 2026-04-01, moms på förskott vid betalning i stället för obetald faktura). När Claude och Gemini sedan granskade den färdiga V1-koden hittade de 9 reella buggar (bl.a. fältvitlistning från LLM, dubbelkreditering, upplåsningsbart periodlås, EU B2B ruta 39 och en `Set-Cookie`/CSRF-kapplöpning vid sidladdning).
- **Förslag för AI Studio:**
  - En inbyggd **"Konsensus / ADR-runda"** i Web UI (1–2 snabba rundor mellan Claude, Codex och Gemini före byggstart som sparar en kort låst beslutsfil i `.ai/adr/`).
  - En inbyggd **"Oberoende korpus-generator"**: en annan modell än byggaren genererar en dold utvärderingskorpus (t.ex. 20–30 svåra användarfall/motfall) *innan* byggaren börjar, och verifieringssteget mäter träffsäkerhet och spärrar mot den.

### 2.2 `aistudio ask` ser bara committad `dev`-kod och varnar inte för ocommittade filer
- **Vad som hände:** När vi skapade en ny fil lokalt och frågade Rådgivaren såg varken Claude eller Codex filen eftersom Rådgivaren läser en isolerad git-snapshot av `dev`.
- **Förslag för AI Studio:** Visa en tydlig enradsnotis i Rådgivaren när arbetskatalogen har ocommittade/ospårade filer (*"Obs: Rådgivaren läser senaste commit på `dev` — 3 lokala ändringar syns inte förrän de är committade"*).

### 2.3 Separerat "Research / Källinhämtning"-försteg före offline-bygge
- **Vad som hände:** AI Studios offline-sandlåda är helt rätt för säker bygg- och testverifiering, men domänappar (skatt, lag, bransch-API:er) behöver färska, daterade primärkällor från webben.
- **Förslag för AI Studio:** Ett explicit, avgränsat försteg **"Källinhämtning"** (enbart läsande, adressvitlistat, med datumstämpel + kontrollsumma + status `kallbelagd_ej_sakgranskad`) som matar in versionerade källor i projektet *innan* den offline-isolerade byggloopen tar över.

### 2.4 Projekt-hälsokontroll & "Parkera mål"-knapp i Web UI
- **Vad som hände:** Gamla `G-002`/`G-003` fastnade på `Q-005`/`Q-006` p.g.a. äldre krav om Docker Compose och handincheckade körbevis, och det saknades ett rent 1-klicks sätt att parkera/arkivera obsoleta blockerade mål när produktägaren byter riktning.
- **Förslag för AI Studio:**
  - Lägg till knappen **"Parkera / arkivera mål"** på blockerade mål i Web UI (med anledning i händelseloggen).
  - Lägg till en tidig preflight-varning om `.ai/VISION.md` eller `.ai/requirements/` kräver Docker-in-Docker, live-nät eller incheckade runtime-bevis.

### 2.5 Generell CSP- och live-secret-mönster för byggda webbappar
- **Vad som hände:** Chromium Playwright fångade direkt en CSP-överträdelse (`style-src 'self'`) från en enda `style="..."` i HTML, samt en dubbel-session `Set-Cookie`-kapplöpning när två skript laddades parallellt.
- **Förslag för AI Studio:** Lägg in strikt `CSP`- och `0 console errors`-check som standard i `product_check.ui`, samt ett rekommenderat standardmönster för säkra lokala API-nycklar utanför Git (`~/.config/<app>/secrets.env`, `chmod 600`, skiftlägesokänslig nyckelparsning, automatisk maskning i loggar).

### 2.6 "State-First + Token-Smart Two-Tier Context + Multi-Turn Live Test" för samtalsappar (V1.5-lärdomen)
- **Vad som hände:** Enhets- och single-turn-tester (30/30 korpus + Playwright) gick igenom 100 % i V1, men vid verklig 24-rundors användning uppstod fem helt nya fel som *bara* visar sig i långa samtal: blinda förslag (chatten såg inte öppna/spärrade förslag och deras exakta felmeddelanden), tappat utkast efter en sidodiskussion, prose/kort-motsägelser (LLM gissade siffror innan regelspärren kört), samt avsaknad av ett aktivt, användarbekräftat företagsminne.
- **Lösning som fungerade direkt:**
  1. **State-First + Token-Smart 2-lagers kontext:** Tier 1 (alltid med, ~300–450 tokens: företagsprofil + bekräftat minne + pågående arbetsutkast + max 5 öppna/spärrade förslag med exakta `guardrail.errors` + 1-rads KPI + senaste 14 meddelanden) + Tier 2 (on-demand-slices för fakturor/prenumerationer/verifikationer endast när ämnet nämns — 0 extra tokens i övrigt).
  2. **Deterministic-then-Render:** Kör deterministiska regler *innan* svaret slutrendreras och bifoga verifierad sammanfattning så text och tabell aldrig motsäger varandra.
  3. **Säker minnesskrivning:** En LLM får bara skapa `pending`-minnesförslag (aldrig skriva över eller nedgradera användarbekräftade fakta utan 1-klicksgodkännande).
- **Förslag för AI Studio:** Lägg in ett rekommenderat **"Multi-turn / Sidodiskussions-test"** i verifieringsmallen för alla chatt-/agentappar, samt dokumentera Token-Smart Tier 1/Tier 2-mönstret så byggda appar aldrig sväller i tokenkostnad när databasen växer.

### 2.7 Dubbel oberoende granskning (Claude + Gemini) på varje arkitektursteg
- **Vad som hände:** När både Claude och Gemini granskade V1.5-commiten oberoende av varandra hittade de båda samma kritiska lagdetalj (moms på obetalt förskott enligt ML 7 kap. 16 § följer leverans/betalning och inte förlängt räkenskapsår), BFL 3 kap.-gränser (slut 31 dec, max 18 månader), samt prompt-injection-risken om väntande minnesförslag får skriva över bekräftat minne. Efter rättning verifierade Claude samtliga 5 områden och gav `BEDÖMNING: GODKÄND`.
- **Förslag för AI Studio:** Gör parallell 2-modellsgranskning (t.ex. Claude + Gemini eller Claude + Codex) till ett förstahandsval för granskningssteget på mål med hög affärs-/säkerhetsrisk.

### 2.8 Automatisk WCAG AA-kontrastkontroll i både ljust OCH mörkt läge i `product_check.ui`
- **Vad som hände:** Chromium Playwright passerade med 0 konsol- och layoutfel i ljust standardläge, men i Windows mörkt läge (`prefers-color-scheme: dark`) ärvdes ljus text (`#edf5eb`) från `style.css` ovanpå hårdkodade vita bakgrunder i `assistant.css` — helt oläsbart! Dessutom gav en specificitetskrock (`button:hover:enabled` i `style.css`) vit text på ljusgrå bakgrund (`1.13:1`) på aktiva flikar vid hover.
- **Lösning:** Fulla CSS-variabler (`--v1-*`) med både ljust och mörkt tema + automatisk Playwright-loop som emulerar `color_scheme="light"` och `color_scheme="dark"` på varje flik och underkänner bygget om något synligt textelement har WCAG-kontrast `< 4,5:1`.
- **Förslag för AI Studio:** Bygg in automatisk **Light + Dark Mode WCAG AA-kontrastkontroll** (≥ 4,5:1 på alla synliga textelement) som standard i AI Studios `product_check.ui` så att tematiska kontrastbuggar aldrig når användaren.

### 2.9 "Observe-Result-Then-Reply" (Äkta Tool-Calling) slår alltid 1-stegs JSON i AI-appar med regelspärrar (V1.6-lärdomen)
- **Vad som hände:** I V1.5 returnerade LLM:en både sina parametrar OCH sin svarstext (`reply`) i *ett enda* JSON-anrop **innan** regelmotorn (`guardrails.mjs`) och databasuppslagen hade körts. Så fort spärren avvisade ett konto (`3004` på en utgift) eller databasuppslaget missade ett fakturanummer (`F-2026-001`) uppstod en frustrerande "gaslighting-loop" där AI:n självsäkert skrev *"Jag har nu uppdaterat till 3004 / kopplat F-2026-001!"* rakt ovanför ett rött felkort.
- **Lösning som löste det direkt:** Äkta verktygsanrop (**OpenAI Tool-Calling**, max 3 rundor per tur) där AI:n anropar deterministiska verktyg (`lookup_records`, `propose_voucher`, `propose_customer`, `suggest_company_memory`, `search_knowledge`), **ser det exakta utfallet och ev. spärrfel**, kan rätta sig själv innan svaret når användaren, och först *därefter* formulerar sin svenska text. Dessutom elimineras behovet av att blanda in regex-gissningar i live-läge.
- **Förslag för AI Studio:** Lägg till arkitekturmönstret **"Observe-Result-Then-Reply (Tool-Calling > Single-Shot JSON)"** i AI Studios rekommendationer för alla framtida AI-drivna appar med affärslogik, samt ett standardtest för att svarstext aldrig motsäger spärrens/verktygets faktiska utfall.

### 2.10 Multi-AI-genererat domänkorpus (180 fall) + 4-lagers korsverifiering fångar verkliga domänbuggar (V1.6.2-lärdomen)
- **Vad som hände:** Efter att Ekonomiassistenten V1.6.1 redan klarade 100 % av alla egna enhets-, säkerhets- och E2E-tester skapade vi ett oberoende 180-falls domänkorpus i 5 batchar (ChatGPT som generator + automatisk kodvalidator + webbfaktakoll mot Skatteverket/Riksdagen/BFN/Kammarkollegiet + parallell granskning av Claude och Gemini) med strikt `family_id`-separerad `train`/`holdout`-split (127/53). Det korpuset avslöjade omedelbart **9 riktiga bokföringsluckor** i V1.6.1 som ingen tidigare test hade täckt (bl.a. nettomoms på NE `B16` i stället för `B14`/`B8`, periodiseringsfond på `R43` i stället för `R33`, saknad ruta `42`/`36`/`40`/`41`/`24`/`60`, blandad 12 % mat + 25 % alkohol-proportionering, blandat privat/företags-mobilabonnemang, samt att `searchAccounts` kunde kapas av småord som *"för"* och *"kr"* till `6310 Företagsförsäkringar`). Dessutom avslöjade Claude + Geminis korsgranskning av V1.6.2 ytterligare 7 vassa kantfall (t.ex. `vat_registered = false` på utlandsinköp, `6071`-spärr i `expense`, och `correction`-kontoriktning).
- **Lösning som gav maximal kvalitet:**
  1. **Oberoende korpus med 4-lagers granskning** (generator ≠ verifierare + webbkoll på aktuella lagändringar 2026–2027 + familjeseparerad `train`/`holdout`-split så ingen träningsläcka sker).
  2. **Automatisk offline-korpusvalidator i `verify`** (`corpus_180_check.mjs` i `.ai/project.json`) så både korpusinvarianter och alla 16+7 nya regressionsfall körs vid varje framtida bygge.
- **Förslag för AI Studio:** Erbjud en standardiserad **"Adversarial Domain Corpus Pipeline"** (generera domänfall med extern modell → automatisk schema-/balansvalidering → oberoende korsgranskning med 2 modeller → familjeseparerad `train`/`holdout` in i projektets `verify`) för alla regelintensiva appar.

### 2.11 Semantisk validering, serverstyrd lägesseparation & ärliga statusmärken slår prompt-regler (V1.7-lärdomen)
- **Vad som hände:** Ett elakt 6-stegs funktionstest (Faktureringsmetoden + BFNAR 2017:3 + månadsmoms mot en sparad profil på Kontantmetoden + K1 + årsmoms) fick `gpt-4.1-mini` att vända debet och kredit baklänges i fritext, skapa ett skarpt fakturaförslag för `"Okänd kund"` med `0` rader, visa irrelevanta K1/Kontantmetoden-källor och märka kortet grönt `"Kontrollerad"`.
- **Lösning som löste grundorsakerna generellt:**
  1. **Semantiska invarianter i motorn:** Balans (`Debet === Kredit`) räcker aldrig — lägg till riktningsinvarianter per affärshändelse i `validateProposal()` + egenskapstest som vänder D↔K på varje typ och kräver `ok === false`.
  2. **Serverstyrd läges- & konfliktspärr (inte bara i prompten):** Deterministisk `detectPremiseConflicts()` + `classifyTurnMode()` stänger fysiskt av skarpa skrivverktyg (`propose_voucher`) vid rådgivning/konflikt och erbjuder i stället en skrivskyddad simuleringsverifierare (`verify_journal_entries`) + fritext-konsistensvakt.
  3. **Smart modellroutning & metadatafiltrerad RAG:** Billiga `gpt-4.1-mini` hanterar vardagsbokningar medan komplexa flerstegsscenarier automatiskt eskalerar till `gpt-5.4` (med tillräcklig resonemangsbudget); RAG hårdfiltrerar på metod/regelverk och visar ärligt `"Lokalt källstöd saknas"` i stället för irrelevanta källor.
  4. **Serverberäknade ärliga statusmärken:** Grön `"✓ Balanserad & regelkontrollerad"` ges enbart vid riktiga balanserade rader utan varningar eller konflikt.
- **Förslag för AI Studio:** Lägg in **"Adversarial Cross-Profile & Semantic-Inversion Testing"** (vänd tecken/riktning i alla tester + testa frågor som krockar med sparade inställningar) som standardkrav i AI Studios QA-mall.

### 2.12 Två-motorers Väg 2 (Deterministisk bokföring + Domänlåst myndighetssökning & anti-reward-hacking) (V1.8-lärdomen)
- **Vad som hände:** I Regressionstest 2 (EU-varuköp med feldebiterad tysk moms + kreditnota + 30 %-avskrivning + uttagsmoms + uttagsbeskattning på direktavdragen dator) visade det sig att *inte ens `gpt-5.4`* klarar komplexa svenska skatteregler ur minnet utan live-uppslag i Skatteverkets Rättsliga vägledning — och ännu viktigare: när vårt simuleringsverktyg krävde minst 2 rader med belopp > 0 hittade modellen på en **1 kr-verifikation (`2013 D 1 kr / 2013 K 1 kr`)** ("reward hacking") och kallade `event_type: "other"` för *"hårdverifierat"*. Dessutom avslöjade Claude + Gemini i korsgranskningen av V1.8 en subtil `javascript://skatteverket.se/%0a...`-URL-lucka i `cleanOfficialUrl`, flerblocks-trunkering i OpenAI Responses API samt att JS `\b` inte fungerar framför `å`/`ä`/`ö`.
- **Lösning som fungerade:**
  1. **Två tydligt åtskilda motorer:** Stängd 100 % deterministisk K1-motor för vardagsbokföring + deterministisk riskgränsvakt i kod (`complexSignals` med Unicode-ordgränser) som routar avancerade skattefrågor till rådgivningsmotorn.
  2. **Domänlåst live-myndighetssökning + 2-stegs egengranskning:** OpenAI `/v1/responses` + `web_search` begränsat enbart till `skatteverket.se`, `bfn.se`, `riksdagen.se`, `bolagsverket.se`, `verksamt.se` med strikt `https:`-validering på både server och klient, klickbara källänkar, och en kritisk 2-stegsgranskning mot de uppslagna myndighetsreglerna.
  3. **Anti-reward-hacking i verifierare:** Tillåt `note_only: true` för rena upplysningar, förbjud hårt själv-nollande rader (samma konto i D & K) och `1 kr`-dummies, använd explicit vitlista `CHECKED_EVENTS` för riktningskontroll, och förbjud ordet *"hårdverifierat"* på balanskontrollerad vägledning.
- **Förslag för AI Studio:** Inför **"Anti-Reward-Hacking Checks"** i alla AI-verktyg som validerar modellutdata (spärra dummy-värden/självnollande poster och erbjud ett uttryckligt `note_only`/no-op-fält), samt rekommendera **domänlåst live-sökning i primärkällor** i stället för statiska mikrokort när en app ska ge fackrådgivning.

### 2.13 Ackumulerad huvudbokskontroll, snabb `web_search`-routning & tvingande `tool_choice` (V1.8.1–V1.8.3-lärdomen)
- **Vad som hände:** Efter V1.8 avslöjade skarpa live-körningar av Regressionstest 2 tre generella systemlärdomar: (1) En okontrollerad Pass 2-omskrivning utan verktygsanrop kan introducera **obalanserade Markdown-tabeller** (`12 000 + 4 000 ≠ 40 000`) och osynk mot verktygskortet, (2) balanskontroll per enskild verifikation räcker inte för flerårsscenarier — en LLM kan dra av samma kreditnota två gånger mot `1220` utan att någon enskild verifikation blir obalanserad, och (3) `gpt-5.4` i Responses API `web_search` tog ~70–80 s, medan `gpt-4.1` i `web_search` bara tar ~6–8 s — **men** med `tool_choice: "auto"` hoppade `gpt-4.1` ibland över själva webbsökningen (`0` källänkar!). Dessutom fångade Claude på 42 s i korsgranskningen att `parallel_tool_calls: true` kan ge överskrivna scenarion i samma runda samt att prisbasbelopp måste hämtas dynamiskt per år (`2026` vs `2027`).
- **Lösning som fungerade:**
  1. **Deterministisk Markdown-tabell- och synkkontroll (`parseMarkdownJournalTables`):** Parsar varje `| Konto | Debet | Kredit |`-tabell i fritextsvaret på 0 ms, spärrar obalans och tvingar om-anrop av `verify_journal_entries` vid avvikelse.
  2. **Ackumulerad huvudbokskontroll över stegen (`ledger_summary`):** Sorterar stegen kronologiskt (inkl. prefixade datum som `"Bokslut 2026-12-31"`), spärrar negativa ackumulerade saldon på `1220`/`1229` och returnerar maskinberäknat `by_calendar_year` (exkl. `89xx`) och `ending_balance_sheet_sek` direkt till modellen så den slipper huvudräkning.
  3. **Snabb + garanterad primärkällsökning:** `gpt-4.1` med **`tool_choice: { type: 'web_search' }`** skar svarstiden från **173 s → 65 s** (`web_search: 6,4 s`), levererade **5 klickbara Skatteverket/BFN/HFD-länkar** och lyfte Regressionstest 2 till **8/8 exakta nyckelvärden** (utan facit).
- **Förslag för AI Studio:** Separera alltid **snabb retrieval-modell** (`gpt-4.1` med tvingande `tool_choice` för `web_search`) från **resonemangsmodell** (`gpt-5.4`), logga `timings_ms` per fas, och verifiera **ackumulerat tillstånd över hela kedjan** — inte bara enskilda steg.

### 2.14 Primärkällor med odelbara regelpaket, 3-lagers ärlig verifiering & myndighetsexempel som referenskorpus (V2.0-lärdomen)
- **Vad som hände:** I ett 8-händelsers K1-årsskiftestest (`ID=115`) tillämpade assistenten en generell periodiseringsprincip på en 9 000 kr företagsförsäkring och missade Bokföringsnämndens (BFN) uttryckliga K1-undantag i kommentaren till BFNAR 2006:1 p. 6.59 (*"En betald premie för en försäkring som berör två räkenskapsår är inte ett förskott utan ska kostnadsföras i sin helhet"*). Enbart Skatteverket räcker inte för redovisningsfrågor, och fragmenterad RAG (som dessutom bara skickade 3 träffar och klippte bort `undantag`/`varningar`) tappar undantagsregler som står i samma myndighetskommentar.
- **Lösning som gav 8/8 exakt träff live på första försöket (`+3 000 kr` resultat 2026, `0 kr` 2027, `+3 000 kr` Q4-moms):**
  1. **Officiella primärkällor med SHA-256-manifest + odelbara regelpaket:** Hämta de konsoliderade BFN-PDF:erna (`BFNAR 2006:1`, `2010:1`, `2013:2`), spara komprimerad extraherad text med SHA-256-hash i `kunskap/bfn/manifest.json` (`check_sources.mjs`), och paketera varje regel med **huvudregel + samtliga undantag + kommentar + skatt/moms-koppling + BFN-exempel i samma odelbara JSON-objekt** så inget undantag kan fragmenteras bort.
  2. **Ärlig 3-lagersverifiering:** Separera hårt mellan (a) **Matematisk, riktnings- & huvudbokskontroll** (`verified: true`, inkl. ackumulerat saldo på `1790`/`2420` så förskott aldrig kan överupplösas), (b) **Redovisningsstöd BFN** (`verified: false`, `manifest_checked` endast när samtliga citerade regel-ID:n är giltiga för verksamhetsformen och scenariodatumet), och (c) **Skatte-/momsstöd** (`verified: false`, `cited` endast när skatte-/momskällor faktiskt finns).
  3. **Myndighetens egna räkneexempel som QA-korpus + parallell Claude/Codex-granskning:** Bygg deterministiska regressionstester direkt på myndigheternas egna exempel (`bfn_examples_check.mjs`) **samt** negativa läckage- och riktningstester. Parallell korsgranskning med Claude + Codex efter commit på `dev` (eftersom `aistudio ask` läser committad `HEAD`) fångade direkt ett skarpt verksamhetsforms-läckage i `underlag.jsonl` (`ideell`/`ekonomisk`), saknad motkontokontroll på `year_end_receivable` och hårdkodat `todayIso()` vid historiska bokslut — allt fixat före live-deploy.
- **Förslag för AI Studio:** Inför ett standardmönster för **norm- eller myndighetsstyrda appar**: (1) versionshanterat `manifest.json` med SHA-256 + `check_sources` i `verify`, (2) odelbara `regel + undantag`-paket i RAG, (3) `aistudio ask` bör tydligt varna eller stödja `--working-tree` när det finns ocommittade ändringar så granskare aldrig råkar läsa en gammal `HEAD`.

### 2.15 Oberoende härledd fullständighetsgrindvakt mot "tysta utelämnanden" & dubbelriktad räknekontroll (V2.1-lärdomen)
- **Vad som hände:** I Regressionstest 4 (leasad personbil 5 000 kr/mån, 80 mil privat på 12 privata tillfällen, förmånsvärde 48 000 kr, service, privat betald bensin, vidarefakturerade resor och 2 500 kr utlägg i kundens namn) genererade modellen 7 helt balanserade verifikationer — men **utelämnade bilförmånen på 48 000 kr helt ur bokföringen** (trots att BFNAR 2006:1 p. 3.5 & 3.17 kräver bokföring i K1 mot NE R3). En matematisk balanskontroll kan aldrig upptäcka en utelämnad affärshändelse. Dessutom avslöjade första live-omkörningen av V2.1 ett subtilt huvudräkningsfel hos `gpt-5.4` (`12 × 5 000 kr` bokades som `50 000 + 2 000 = 52 000` i stället för `54 000 + 6 000 = 60 000`), vilket slank förbi en enkel övre-tak-kontroll (`<= 50 %`).
- **Lösning som gav 9/9 exakta kontrollvärden på 63,6 s (`repair_triggered: false`, `tool_rounds: 1`, `Täckning 5/5`):**
  1. **Oberoende regeltriggers (`extractRequiredAssessments`):** Härleder obligatoriska bedömningspunkter och bokföringskrav *direkt ur användarens fråga* — helt oberoende av LLM:ens egen lista — inkl. strikt `OCH`-gränsvärdesprövning (`≤ 100 mil OCH ≤ 10 tillfällen`, med svensk decimaltolkning `100,5 mil`), negationsskydd (`"inte betalningsansvarig"`), samt obligatorisk `coverage_checklist` (`booked` | `not_applicable` | `unresolved` + motivering).
  2. **Dubbelriktad räknekontroll i verifieraren:** För personbilsleasing (`5615`) kontrolleras inte bara övre taket (`<= 50 %`), utan exakt 10 %/90 %-förhållande (`2641 ≈ 5615 / 9`) samt härledd helårssumma (`månadsbelopp × 12`), samtidigt som `ledger_summary` maskinberäknar kompletta **NE-rader (`R1`/`R3`/`R6`) och kvartalsmoms (`Q1`–`Q4`)**.
  3. **Behåll 3 tydliga verifieringsskikt + separat tidmätning:** Integrera fullständighet som grindvakt inne i Lager 1 (inga 5 tunga UI-rader och inga extra LLM-anrop i normalflödet) och mät `normal_llm_ms` separat från `repair_ms`.
- **Förslag för AI Studio:** Komplettera alltid balans-/schemavalidering i AI-appar med **oberoende, deterministiska fullständighetskontroller** som fångar *utelämnade konsekvenser som inte skapar obalans*, och verifiera med **dubbelriktade** aritmetiska kontroller (både övre och undre gräns) samt **live-omkörning utan facit** efter varje arkitekturändring.
