---
id: adversarial-qa
title: Adversariell QA, semantisk verifiering och blinda holdout-prov
provenance: AI Studio 1.3.0 distilled from multi-round blind holdout QA methodology
verified: unit tests, schema checks and 30 blind holdout scenarios
sensitivity_checked: yes
roles: [plan, test, review, product, audit]
paths: ["tests/**", "test/**", "*qa*", "*check*", "*verify*", "*guardrail*", "*eval*"]
summary: Semantisk riktningsinversion, exekverbara regelexempel i manifestkontroll, oberoende fullständighetsgrind och frysta blinda holdout-tester.
---

# Adversariell QA för regel- och AI-system

## 1. Semantisk riktnings- och gränsvärdestestning
- En matematiskt balanserad post kan ändå vara helt bakvänd (omvänd debet/kredit eller fel tecken). Skriv negativa testfall som medvetet inverterar riktningen och verifiera att motorn underkänner dem.
- Testa alltid exakt på och precis över lagstadgade gränsvärden (t.ex. `<= 100` vs `101`, exakt datum före/efter ikraftträdande, egna tak vs kombinerade tak).

## 2. Exekverbara exempel i regelpaket
- Varje datumversionerat regelpaket med beräkningsformel ska innehålla konkreta `exempel` (indata + förväntat exakt heltalsutfall).
- Kör samtliga exempel automatiskt i projektets käll- och integritetskontroll så regeltext, årsparametrar och kod aldrig kan glida isär.

## 3. Oberoende fullständighetsgrind (tysta utelämnanden)
- Låt aldrig en granskning enbart kontrollera de delhändelser som språkmodellen själv råkade ta med — då upptäcks inte tysta utelämnanden.
- Härled obligatoriska bedömningspunkter oberoende från användarens krav/prompt och kräv att varje punkt antingen åtgärdas, motiveras som ej tillämplig eller markeras olöst.

## 4. Frysta blinda holdout-prov (skilj alltid på blind och omkörning)
- Att rätta ett fel och köra om samma testfall bevisar bara regressionsskydd, inte generalisering.
- Validera generella grundorsaksfixar mot **helt nya, osedda fall** på fryst kod utan förhandsanpassning, och rapportera blinda träffar separat från omkörningar.

## 5. Visuell och säkerhetsmässig produktkontroll
- Kontrollera webb-UI i både ljust och mörkt läge (`1440x900` och `390x844`) för WCAG AA-kontrast, overflow, klickytor och runtime-CSP-brott.
