# Verifierade mönster

Här ligger återanvändbara mönster som teamet har verifierat i minst ett projekt. Varje mönster är en egen fil
med ett huvud mellan två rader med tre bindestreck och fälten id, title, provenance, verified och
sensitivity_checked. Fältet provenance anger projekt, mål och commit. Fältet verified anger hur mönstret
prövades. Fältet sensitivity_checked är yes när filen saknar projektspecifika och personliga uppgifter.

Testsviten underkänner en mönsterfil som saknar något fält, innehåller något som liknar en hemlighet, en
e-postadress, en hemkatalog eller ett personnummer. Mönster kommer hit genom ett mål i AI Studios eget förråd
och blir giltiga först när en släppt motorversion aktiveras.

Observationer från körningarna blir aldrig mönster av sig själva.
