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
