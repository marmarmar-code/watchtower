# Drift av en selvstendig installasjon

Installasjonseieren følger opp Actions, nøkler og kildefeil. Den faglige eieren
vedlikeholder overvåkingslisten og vurderer treff. Ha en stedfortreder med nødvendig
GitHub-tilgang og en medeier av Teams Workflow. Upstream overvåker ikke installasjonen.

## Les status lokalt

Kjør fra kodekatalogen med en oppdatert lokal kopi av privat runtime:

```bash
python -m watchtower --version
python -m watchtower status --config ../watchtower-runtime/config/watchtower.toml --state-dir ../watchtower-runtime/state
```

Status viser sist vellykkede henting, intervall, antall hentede elementer og
registrerte begrensninger. Den kontakter ingen eksterne kilder.

| Status / kode | Betydning og tiltak |
| --- | --- |
| `IKKE STARTET` | Ingen registrert vellykket henting. Fullfør oppsett/baseline. |
| `FORSINKET` | Sist henting er eldre enn intervallet pluss 15 minutters slingringsmonn. Se Actions og scheduler. |
| `FEIL` | Siste forsøk feilet. Undersøk privat `_status.json`, tilgang og kildeformat. |
| `result_window_full` | Doffin fylte siste tillatte side. Eldre treff kan ligge utenfor vinduet. Avgrens søket eller øk `max_pages` bevisst, opptil 5. Med `lookback_days` kan søket avgrenses til 1–90 dagers overlapp med `issueDateFrom`, men et fullt tidsvindu må fortsatt undersøkes. |
| `no_overlap_with_previous_window` | Et fullt Doffin-søk gjenfant ingen tidligere lagret ID. Undersøk mulig hull etter avbrudd eller endret søk. |

Bruk `lookback_days` bare når den valgte Doffin-søkestrategien kan tåle
den historiske grensen. Første aktivering fra et ubegrenset søk
beholder tidligere identiteter og varsler fortsatt om nye treff i det
innsnevrede vinduet. Utvidelse av et eksisterende begrenset søk lærer
historiske treff stille for å unngå falske nyhetsvarsler.
Et tidsvindu er ikke garantert historisk fullstendig etter avbrudd som
varer lenger enn vinduet. Ikke anta at tidsfilteret reparerer
søk med flere treff enn tilgjengelige sider.

Doffin-markeringene stanser ikke varsling av hentede treff. De vises også i den
anonymiserte Actions-oppsummeringen som `coverage_limited`. En slik markering er
et dekningsvarsel, ikke en HTTP-feil, og gir ikke gjentatte driftsmeldinger til
kanalen. `status` returnerer fortsatt 0 når den tekniske driften er frisk, men
viser `LIMITED COVERAGE`. Feil eller forsinkelse gir returkode 2.

`ingen registrert begrensning` er ikke en garanti for fullstendighet. RSS-feeder har
ofte korte historiske vinduer, Doffin kontrollerer bare konfigurert vindu, Euronext
følger valgte utstedersider, og SSB-adapteren leser tabellbeskrivelser uten selve tallene.
En vellykket henting beviser heller ikke at kildens publiserte data er ferske.

## Feil, nye forsøk og driftsvarsler

Ved en mislykket kildekontroll bevarer Watchtower siste gyldige data og
registrerer tidspunktet da feilen først ble sett. Kilder med feil blir ikke
deaktivert. De prøves igjen etter 5 minutter, deretter 15 minutter og
deretter tidligst hvert 60. minutt mens feilen vedvarer, men aldri oftere enn
kildens ordinære intervall etter tredje feil. Ved HTTP 429 avsluttes forsøket
uten gjentatte kall i samme request. En gyldig Retry-After (sekunder eller
HTTP-dato) respekteres også mellom kjøringer; lange ventetider legges til
neste henting i stedet for å holde runneren opptatt. En 429 stanser videre
kall til samme vert i kjøringen frem til ny tillatt tid. Stortingets
dokumenterte grense er 100 kall per minutt; alle adaptere deler et rullerende
budsjett på 80 kall per minutt for denne verten. Det betyr ikke at en delt
runner-IP aldri kan bli ratebegrenset. En vellykket kontroll
nullstiller denne ekstra ventetiden og gjenopptar kildens ordinære intervall.
Dette reduserer gjentatte kall når en ekstern tjeneste har problemer.
Ved en ny installasjon uten tidligere `retry_after` benyttes eksisterende
siste vellykkede kontroll til første forsøk.

Gjentatte tekniske kildefeil grupperes i korte meldinger, særlig når mange
overvåkede selskaper bruker samme integrasjon. Slack/Teams får en melding
ved vedvarende feil (to mislykkede forsøk) og én eskalering når en faktisk
mislykket ny kontroll viser at feilen har vart over 24 timer. Meldingen
gjentas ikke ved hvert femminutters scheduler-tikk. Kritiske oppsettsfeil,
manglende lagring og leveringsfeil behandles fortsatt separat og skal ikke
kamufleres som kjente kildefeil.

Nye eller bortfalte dekningsbegrensninger rapporteres som statusendringer,
ikke som gjentatte fullstendige feilvarsler. Et Doffin-søk med
`result_window_full` er fortsatt begrenset selv om kjøringen er teknisk frisk.
Når en kilde blir frisk etter minst to normale kontrollintervaller uten
vellykket kontroll (minst én time), registrerer Watchtower **mulig udekket
historikk**. Ved en registrert kildefeil er terskelen høyst 24 timer. Også
et langt opphold uten registrert kildefeil kan registreres, for eksempel
etter at scheduler har stått stille. Det betyr ikke at dokumenter faktisk
er tapt, og det betyr heller ikke at en vellykket ny kontroll fyller
historiske hull. Eventuell innhenting må vurderes etter den aktuelle
kildens historikk-/API-kontrakt, ikke ved å sende gamle elementer som nye.

Privat `state/_status.json` lagrer `retry_after`, `error_since`
og én kjørings `recovery_gaps` (antall timer). Fra og med denne endringen
beholdes også `historical_gap_windows`: første uverifiserte tidspunkt, siste
gjenoppretting og antall registrerte avbrudd per kilde. Dette vises i
privat `status`, uavhengig av den aktuelle HTTP-helsen. Intervallet er en
omsluttende periode, ikke et sammenhengende avbrudd. Nye vellykkede kjøringer
fjerner ikke denne historikken. En kildevis gjennomgang av opprinnelig
publiseringshistorikk må dokumenteres separat; eldre avbrudd kan ikke
rekonstrueres automatisk. Disse verdiene er driftsmetadata, ikke publiserbare
kildeopplysninger. Forløp og eventuelle
manglende nyheter må vurderes redaksjonelt; aldri nullstill state for å
få grønn status.

Ved avgrensning av `seen` beholdes fortsatt synlige identiteter før eldre
identiteter som ikke lenger er i uttrekket. Hvis selve uttrekket inneholder
flere unike identiteter enn den angitte historikkgrensen, registreres
`seen_history_limit`: historikken er da for liten til å garantere at
uendrede elementer ikke dukker opp som nye. Gjennomgå grensen og kildens
uttrekkskontrakt; ingen automatisk økning av grensen eller nullstilling.
En validert RSS-kilde skal ikke regnes som frisk ved feil dokumentformat,
ufullstendige elementer eller uforklarlig tomt uttrekk.

## Forskningsrådets resultatoversikt

Ved automatisk oppdagelse av utlysninger kontrolleres hele den offisielle
utlysningslisten ved hver henting. Hvis antall publiserte resultatsider
overskrider `max_discovery_calls`, leses en avgrenset gruppe per kjøring
i stedet for å forkaste hele kilden. Kallbudsjettet øker ikke. Nyoppdagede
sider får delvis prioritet, mens en vedvarende kø sikrer at tidligere
sider også kontrolleres på nytt. Ved budsjett én brukes køen alene.

`research_discovery_batched` betyr at én kjøring ikke er et komplett,
ferskt uttrekk. Privat kilde-state viser kø og siste vellykkede henting per
side. Med 23 sider og budsjett på åtte trengs normalt tre vellykkede runder
for en full rotasjon. Nye eller korrigerte resultater kan derfor oppdages
senere enn kildens vanlige intervall. En avbrutt batch flytter ikke køen
eller erstatter gamle data. Ubesøkte sider beholder sine sist aksepterte
rader; de rapporteres ikke som nye observasjoner. Varsling for den første
grunnlinjen undertrykkes per side; senere nye utlysninger vurderes normalt.
Hvis de valgte sidene samlet overskrider `max_records`, behandles bare
hele resultatsider innenfor radbudsjettet. `research_discovery_row_budget`
angir at resten ble utsatt. Første utsatte side står fremst i neste kø,
og tidligere godkjente rader og eventuell utestående grunnlinje beholdes.
En enkelt side som selv overskrider grensen er fortsatt en feil.
Beholdt historikk er avgrenset av `max_retained_records` (som normalt er
lik `max_records`), uavhengig av det ferske radbudsjettet. Innvilgelser
som oppdateres eller forsvinner mellom to besøk kan ikke garanteres fanget
opp. Kildens konfigurerte år må fortsatt vedlikeholdes bevisst.

## Korte, gjentatte kildefeil

Privat kildestatus beholder de siste åtte observerte og gjenopprettede
feilepisodene med første feil, vellykket kontroll og antall mislykkede
kontroller. Historikken vises i ordinær privat helserapport, også når
avbruddet var for kort til å registrere et historisk dekningshull. Den
beviser ikke tapte hendelser eller en bestemt årsak. Redigert offentlig
status, varslingsvilkår og kontrollintervaller er uendret.

## RSS-feil

Nye startpakker bruker én kilde per feed. I eksisterende konfigurasjoner med flere
feeder i samme blokk vil én feil fortsatt stoppe hele blokken. En oppdeling lager
nye kilde-ID-er og dermed nye, stille baselines. Gjør dette som en kontrollert endring.

En tom feed er som standard feil. Hvis en bestemt feed lovlig er tom, sett
`allow_empty = true` på denne RSS-kilden. Ugyldig XML og elementer uten nødvendig
identitet eller tittel blir fortsatt avvist. Første gyldige, tomme baseline gjør
at senere publiseringer kan varsles.

## Les varselhistorikken

```bash
python -m watchtower history --state-dir ../watchtower-runtime/state --limit 20
python -m watchtower history --state-dir ../watchtower-runtime/state --latest
```

`_alert_audit.json` beholder de siste 500 registrerte varslene. `_latest_alerts.json`
beholder hele den siste runden med varsler, også når detaljutsending ble erstattet
med en oppsummering. Listen byttes først ut ved neste varselrunde, ikke ved en tom kjøring.

Fra 0.5 lagres tittel, original lenke, publiseringsdato når tilgjengelig, trefford,
endringsdetaljer og en stabil `alert_id`. `delivery` angir `detail` eller `summary`.
`sent_at` betyr at webhook-kallet returnerte uten feil, ikke at et menneske har lest
varselet. Eldre audit-rader beholdes og mangler de nye feltene.

## Gjenoppretting etter varslingsfeil

Fra 0.5 lagres hele leveringsplanen i privat `state/_outbox.json` før utsending.
Hver meldingspakke får en kvittering etter at webhooken har svart uten feil.
Ved neste ordinære `run` behandles en uferdig kø først: pakker med kvittering
hoppes over, resten sendes, og kilde-state og historikk ferdigstilles. Denne
kjøringen henter ikke nye kildeelementer; neste kjøring gjenopptar overvåkingen.
`dry-run` sender ikke køen og endrer ingen filer.

`status` viser `pending_batches` og `pending_delivery`. Sistnevnte kan være 1
selv når alle pakkene er sendt, hvis lagring av state/historikk gjenstår. Status
er da `NEEDS ATTENTION` og returkode 2. Bruk siste Actions-kjøring til å finne
om feilen gjelder kanaltilgang eller lagring. Etter retting kjører du `run` igjen.
Det kreves ingen separat database eller manuell flytting av meldinger.

Ikke slett eller rediger en ventende kø som generell feilretting. Behold samme
varslingskanal til køen er tømt. Bytte av leverandør (Teams/Slack) avvises mens
køen er aktiv; bytte av webhook innen samme leverandør kan sende resten til den
nye kanalen. Stans og vurder køinnholdet lokalt hvis en kilde deaktiveres mens
meldinger fra den allerede ligger klare. Kjør bare én skriver mot samme runtime.

Dette gir gjenoppretting etter ordinære delvise feil, ikke nøyaktig én levering.
Hvis webhooken mottar meldingen, men svaret går tapt, kan et nytt forsøk gi en
kopi. Det samme gjelder krasj etter sending og før lokal kvittering, eller tap av
GitHub-runneren før privat state er pushet. Workflowen forsøker å lagre state
også etter en vanlig kjøringsfeil; kansellering, timeout eller push-feil kan
fortsatt hindre det. En stabil `alert_id` hjelper med å kjenne igjen kopier.
`delivery_id` gjør ferdigstilling av samme kø idempotent i den lokale historikken.

Køen inneholder private varseltekster og planlagt state. Den hører bare hjemme i
den private runtimen. Historikken beholder de siste 500 varslene og hele siste
varselrunde; dette er ikke et komplett dokumentarkiv. Git-historikken kan beholde
eldre private køversjoner selv etter at den aktive køen er tømt.

## Når tidsplanen stopper

Kontroller siste monitor, siste scheduler og privat `last_checked_at`. En kansellert
scheduler kan være normal når en etterfølger overtar. Start scheduler manuelt ved
behov, og kontroller også at en senere naturlig cron-hendelse virker.

En statuskommando inne i samme workflow kan ikke varsle om at workflowen aldri
starter. Installasjoner med krav til dette må ha en uavhengig kontroll som lokal
driftsansvarlig eier. Den eksisterende scheduler-kjeden bruker runner-tid også mens
den venter; vurder kostnader før den eventuelt flyttes til et privat koderepo.

## Før du ber om hjelp

Kontroller kanal, secrets, runtime-kobling og siste kildefeil. Del bare versjon,
anonymiserte totaltall, feiltype og et syntetisk eksempel i offentlige issues.
`--redact-output` kan brukes på `status`, `history`, `run` og `dry-run`. Søkeverdier,
private kilde-ID-er og urenset varselhistorikk skal ikke deles offentlig.
