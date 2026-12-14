---
id: ai-app-architecture
title: Robust arkitektur för AI-drivna verksamhetsappar
provenance: AI Studio 1.3.0 distilled from multi-round production builds and blind holdout evaluations
verified: unit tests, schema checks and 30 blind holdout scenarios
sensitivity_checked: yes
roles: [plan, build, review, audit]
paths: ["src/**", "app/**", "demo/**", "server/**", "api/**", "*llm*", "*assistant*", "*agent*", "*guardrail*", "*rag*"]
summary: Två-fas verktygsanrop (Observe-Result-Then-Reply), state-first 2-lagers kontext, strikt typade verktygsscheman och separation mellan deterministisk regelmotor och LLM.
---

# Arkitekturmönster för AI-drivna appar

## 1. Observe-Result-Then-Reply (två-fas verktygsanrop)
- Låt aldrig språkmodellen beräkna kritiska belopp, moms, skatt eller saldon i fritext.
- Modellen anropar först deterministiska läs-/beräknings-/verifieringsverktyg och formulerar svaret först efter att den observerat det exakta verktygsresultatet.
- Synkronisera siffror i fritext mot det verifierade verktygsresultatet (särskilt efter reparationer/omkörningar).

## 2. State-First 2-lagers kontext
- Injicera alltid aktuellt strukturerat systemtillstånd (aktiv profil, metod, räkenskapsår, öppna utkast/poster) överst i systemkontexten och håll konversationshistoriken kort.
- Skilj tydligt på **rådgivning** (skrivskyddad simulering som får anta användarens profil med varning) och **skarp ändring** (strikt låst till aktiv profil).

## 3. Strikt typade verktygsscheman (JSON Schema)
- Deklarera alltid explicita `properties` med typer och beskrivningar för varje valfri parameter i tool-calling-scheman.
- Undvik generiska `params: { type: "object" }` utan `properties` — språkmodeller utelämnar annars tyst valfria nycklar (t.ex. tidigare utnyttjade tak eller betalningsdatum).

## 4. Två-motor-arkitektur och bokföringsinvarianter (Anti-Reward-Hacking)
- Separera **LLM-resonemang** från **deterministisk regel- och matematikkontroll** (heltalsören, datumversionerade regelpaket med årsparametrar).
- Härled rapporter och sidoeffekter från **faktiska data/konton**, inte från modellens valda `event_type`-etikett.
- Avvisa artificiella utfyllnadsposter (t.ex. 1-kronorsrader) och håll olika verifieringsskikt åtskilda: matematisk balans, semantisk riktning och regelstöd.

## 5. Snabb retrieval + selektiv modell-eskalering
- Använd snabb/billig standardmodell för enkla vardagssvar och eskalera bara till stark resonemangsmodell vid flerstegsfall, datumskiften, regelkonflikter eller tvetydighet.
- Vid delfrågor i samma meddelande: splitta retrieval per delfråga och reservera primär kvot för normgivande grundkällor så de inte trängs undan.
