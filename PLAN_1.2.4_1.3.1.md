# Implementeringsplan: AI Studio `1.2.4` → `1.3.0` → `1.3.1`

Denna plan omsätter lärdomarna från [AISTUDIO_LEARNINGS.md](./AISTUDIO_LEARNINGS.md) (§1.1–1.2 och §2.1–2.13) och har **korsgranskats av både Claude och Gemini**. Samtliga säkerhets-, tråd-, schema- och omfångssynpunkter från båda granskarna är inarbetade nedan.

---

## Release-uppdelning (låg risk, stegvis verifiering)

1. **Release `1.2.4` — Stabilitet, Rådgivare & Målstyrning:** Snabba buggfixar, säkert CLI/Rådgivare-flöde och atomisk parkering/återaktivering av mål. Släpps och verifieras fristående först.
2. **Release `1.3.0` — Kvalitetsmotor för UI, Preflight & Arkitekturmönster:** Light+Dark WCAG AA-kontrast & CSP-kontroll i Playwright-sandlådan, heuristisk sandlåde-preflight och selektiva arkitekturmönster i `memory/patterns/`.
3. **Release `1.3.1` — Parallell 2-modellsgranskning (`review.reviewers: 2`):** Egen avgränsad release för verifieringsflödet med strikt trådsäkerhet (separata skrivskyddade snapshots per granskare, alla SQLite-skrivningar i huvudtråden).

*(Sparas till `1.4.0`: Nätverkskopplat "Källinhämtnings-försteg" §2.3 och fristående "Adversarial Domain Corpus-generator" §2.10, för att hålla offline-sandlådans nätverkspolicy oförändrad i `1.2.x`/`1.3.x`.)*

---

## Release `1.2.4` — Stabilitet, Rådgivare & Målstyrning

### 1.1 Laga kvotkrasch i Rådgivaren (`reset_at` → `reset`)
- **Filer:** `aistudio/advisor.py`, `tests/test_advisor_readonly.py`
- Byt `r.reset_at` → `r.reset` på rad 819 i `advisor.py`. Bekräfta cooldown, automatisk fallback vid `auto`, och snyggt kvotmeddelande när agenten är pinnad.

### 1.2 Stöd för `--stdin` och `-` i `aistudio ask` / `chat`
- **Filer:** `aistudio/__main__.py`, `tests/test_units.py`
- Stöd `--stdin` och `message == ["-"]` så prompter med `->`, kodblock och flaggor aldrig krockar med `argparse`.

### 1.3 Säker notis om lokala ocommittade ändringar i Rådgivaren
- **Filer:** `aistudio/advisor.py`, `aistudio/webui.py`, `tests/test_advisor_readonly.py`
- Kör `git -c core.fsmonitor= -c core.hooksPath=/dev/null --no-optional-locks status --porcelain` (`shell=False`, timeout 3 s).
- Returnera enbart antal (`dirty_files: int`) och generisk notis — exponera aldrig filnamn på ospårade lokala filer (t.ex. `.env`).

### 1.4 Atomisk "Parkera / Återaktivera mål" + "Fråga rådgivaren om beslutet"
- **Filer:** `aistudio/store.py`, `aistudio/project.py`, `aistudio/__main__.py`, `aistudio/webui.py`, `tests/test_webui_ux2.py`, `tests/test_webui_contract.py`
- Atomisk CAS-transaktion (`BEGIN IMMEDIATE` + `UPDATE goals SET status='parked' WHERE id=? AND status IN ('queued', 'blocked', 'paused')`); returnera `409 Conflict` för `running`/`planning`/`done`/`released`.
- Stäng öppna målfrågor (aldrig D6-releasefrågor) i samma transaktion; besvarande av stängd parkerad fråga ger `409`.
- Lägg till `project.unpark_goal` (`POST /api/goal/unpark` + CLI) och hantera `parked` i `next`, `run`, `status`, release och Web UI.
- Knappen **"Fråga rådgivaren om detta"** på beslutskort i Web UI förifyller Rådgivaren utan att automatiskt besluta.

---

## Release `1.3.0` — UI-kvalitetsmotor, Sandlåde-preflight & Arkitekturmönster

### 2.1 Light + Dark Mode WCAG AA-kontrast & strikt CSP i `product_check.ui`
- **Filer:** `aistudio/sandbox.py`, `aistudio/config.py`, `aistudio/conductor.py`, `aistudio/prompts.py`, `tests/test_webui_browser_design.py`
- Bakåtkompatibel schemautökning (`color_schemes`, `contrast_check`, `strict_contrast: false` default).
- `securitypolicyviolation` via `page.addInitScript` före `page.goto`; mät appens egen CSP i kontrollsandlådan.
- WCAG 2.1 i `light` + `dark` (exkl. `disabled`, `sr-only`, gradienter/`backgroundImage !== 'none'`); sanera/trunkera DOM-textutdrag och CSP-URI:er mot prompt-injection; utöka timeout för 2×2 vyer.

### 2.2 Heuristisk sandlåde-kompatibilitetskontroll för `.ai/VISION.md` & kravfiler
- **Filer:** `aistudio/project.py`, `aistudio/advisor.py`, `aistudio/webui.py`, `tests/test_units.py`
- Read-only, negationsmedveten heuristisk varning i `next`, Rådgivaren och Web UI om krav tyder på Docker-in-Docker, live-nät i tester eller handincheckade körbevis.

### 2.3 Selektiva återanvändbara arkitekturmönster i `memory/patterns/`
- **Filer:** `memory/patterns/ai-app-architecture.md`, `memory/patterns/adversarial-qa.md`, `memory/patterns/README.md`
- Opt-in / tagg-styrda mönster med fast teckentak (Observe-Result-Then-Reply, State-First 2-lagers kontext, Semantisk riktningsinversion, Två-motor-arkitektur & Anti-Reward-Hacking, Snabb retrieval + resonemangsmodell).

---

## Release `1.3.1` — Parallell 2-modellsgranskning (`review.reviewers: 2`)

### 3.1 Trådsäker parallell granskning (förenklad, robust V1)
- **Filer:** `aistudio/config.py`, `aistudio/conductor.py`, `aistudio/webui.py`, `tests/test_units.py`
- `review.reviewers` (`1` default, `2` opt-in); Web UI-toggle validerar schema och uppdaterar betrodd baslinje.
- Separata skrivskyddade snapshots per granskare; arbetstrådar kör enbart `ad.invoke(...)` med stopp-/timeout-städning; alla SQLite-/ledger-skrivningar sker sekventiellt i huvudtråden efter `join` i deterministisk agentordning.
- Enkel V1-sammanslagning: `[<agent>]`-taggade blockers, `CHANGES` vinner, graciös fallback till 1 granskare + `review_degraded` vid kvot/timeout.

---

## Verifierings- & releasechecklista (per release)
1. Full Python-testsvit under `tests/`.
2. Parallell kodgranskning (Claude + Gemini) före commit.
3. Uppdatering av `VERSION`, `DELTA.md` och `MANIFEST.json`.
