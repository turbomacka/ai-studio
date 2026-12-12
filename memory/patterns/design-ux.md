---
id: design-ux-default
title: Skandinavisk redaktionell design- och UX-standard
provenance: AI Studio 0.1 built-in design and UX baseline
verified: unit tests and visual review checklist
sensitivity_checked: yes
roles: [plan, build, review, product]
paths: ["src/**", "app/**", "web/**", "frontend/**", "components/**", "*.css", "*.tsx", "*.jsx", "*.html", "*.vue", "*.svelte"]
summary: Skandinavisk redaktionell tydlighet, stram färgpalett, tabulära siffror, låg vardagsfriktion, WCAG AA och responsivitet (1440x900 & 390x844).
---

# Design- och UX-standard (Skandinavisk redaktionell tydlighet)

## 1. Modern nordisk produktdesign och färgpalett
- Bygg moderna, luftiga gränssnitt med tydlig visuell struktur (tänk Linear, Stripe, Notion): ren sidomeny eller toppnavigering, upphöjda ytor (`--surface`) med skarpa `1px` hårlinjer och diskret djup mot en lugn bakgrund (`--bg`).
- Stöd både ljust och mörkt läge via CSS-variabler (`prefers-color-scheme` + valfri växlare) med hög kontrast och **en tydlig accentfärg** för den primära åtgärden per vy samt färgade semantiska status-chips (grön/blå/amber/röd).
- Undvik gråa, platta "myndighetsblanketter" från 90-talet lika mycket som regnbågsgradienter och skrikiga effekter — sikta på samtida hantverk, tydlig typskala och snabbskannad layout.

## 2. Siffror, tabeller och svensk formatering
- Använd alltid `font-variant-numeric: tabular-nums` på belopp, antal, procentsatser och datumkolumner; högerjustera numeriska kolumner i tabeller.
- Använd svensk formatering: mellanslag som tusentalsavgränsare, komma som decimaltecken (`1 249,00 kr`) och ISO-datum (`YYYY-MM-DD`) eller tydlig svensk datumform.
- Gör tabeller snabbskannade med tydliga kolumnrubriker, lagom radhöjd och tydlig summering.

## 3. Sömlös vardags-UX utan teknisk friktion
- De vanligaste användarflödena ska nås på **högst två klick** med smarta förval och grafiska väljare — tvinga aldrig användaren att skriva råa filsökvägar eller kopiera CLI-kommandon för vanliga åtgärder.
- Lyft väntande beslut och viktiga statushändelser högst upp i vyn med direktåtgärder utan sidomladdning.
- Ge hjälpsamma tomma tillstånd med konkret nästa steg (aldrig bara en tom ruta eller rå `null`/`undefined`).
- Skriv felmeddelanden på klar, hjälpsam svenska som förklarar vad som gick fel och hur användaren rättar det.
- Destruktiva åtgärder ska ha trygg ångra-funktion eller tydlig bekräftelse med låg friktion.

## 4. Responsivitet och tillgänglighet
- Alla vyer ska fungera rent i både **datorvy (`1440x900`)** och **mobilvy (`390x844`)** utan horisontell scroll (overflow), överlappande text eller avklippta kontroller.
- Uppfyll **WCAG AA**-kontrast (minst 4,5:1 för brödtext och 3:1 för stor text/UI-komponenter) och full tangentbordsnavigering med synligt fokus.
- På mobil (`390x844`) ska primära knappar, länkar och formulärkontroller ha minst **`44x44 px`** klickyta.

## 5. Underkännandekriterier för produkt- och skärmdumpsgranskning
Underkänn (`FAIL`) med konkret bevis vid något av följande:
- Konsolfel, ohanteterade sidfel eller trasiga resurser (4xx/5xx).
- Horisontell overflow, överlappande eller avklippta element i `1440x900` eller `390x844`.
- Saknad primäråtgärd, otydliga eller trasiga tabeller/belopp, engelsk/teknisk jargong i svenska flöden eller klickytor tydligt under `44x44 px` på mobil.
