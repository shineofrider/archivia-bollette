# Archivia Bollette

Servizio self-hosted per acquisire le bollette di **Alperia (corrente)**, **Iren (gas)** e **Umbra Acque (acqua)** dalla stessa casella Gmail, archiviarle su OpenMediaVault e inviare notifiche a Home Assistant.

## Stato delle funzionalità

| Funzione | Stato |
|---|---|
| Controllo Gmail via IMAP/TLS, senza Gmail API | Implementato |
| Archiviazione e lettura dei dati di fatturazione dai PDF Alperia | Implementata |
| Archivio, deduplicazione SHA-256 e SQLite | Implementato |
| Notifiche via webhook Home Assistant | Implementato |
| Rilevamento email di emissione Iren | Implementato |
| Accesso a IrenYou e lettura elenco fatture | Implementato nel codice; da validare sul portale reale |
| Download Iren, baseline iniziale e riconoscimento nuove fatture | Implementato nel codice; da validare sul portale reale |
| Lettura importo, data emissione e scadenza dal portale Iren | Implementata quando i dati sono presenti nel testo della pagina |
| Link email e download PDF Umbra Acque | Implementato nel codice; primo download reale da collaudare |

Il flusso Alperia è pronto per l'uso. L'automazione Iren è stata adattata alle schermate e ai percorsi forniti, ma il primo download reale deve ancora essere verificato. Non aggira CAPTCHA o sistemi MFA.

## Percorsi archivio

Il volume OMV viene montato in /archive:

- /archive/Corrente/YY_MM.pdf
- /archive/Gas/YY_MM.pdf
- /archive/Acqua/YY_MM-MM.pdf

Esempi: Corrente/26_11.pdf, Gas/26_11.pdf, Acqua/26_08-09.pdf. Se esiste già un documento diverso con lo stesso nome, non viene sovrascritto: viene salvata una variante con suffisso hash. Le cartelle vengono create automaticamente.

## Acquisizione Gmail

- Host imap.gmail.com, porta 993, TLS.
- Cartella INBOX, modificabile in Environment.
- Alperia: mittente noreply@alperia.eu, oggetto che inizia con Nuova fattura disponibile (senza vincoli su Nr. o sul numero fattura).
- Iren: mittente noreply@mail.clienti.irenyou.gruppoiren.it, oggetto esatto Emissione Bolletta.
- Umbra Acque: mittente no-reply@umbraacque.com, oggetto che inizia con My Umbra Acque: nuova bolletta web .
- Controllo predefinito ogni 5 minuti.
- Le email vengono lette in modalità read-only, senza marcarle come lette o eliminarle.

Per IMAP usare una password per app Google se disponibile con verifica in due passaggi, oppure in futuro autenticazione OAuth2. Non inserire la password principale Google.

## Installazione su OpenMediaVault (GUI Compose, senza Portainer)

Il progetto viene pubblicato come immagine GHCR. Non occorre clonare il repository sul NAS né installare Git: OMV scarica il Compose e Docker scarica l'immagine già costruita da GitHub Actions.

1. Verifica che openmediavault-compose sia installato e configurato in Services → Compose → Settings.
2. Apri Services → Compose → Files → + → Add from URL.
3. Inserisci l'URL raw:
   https://raw.githubusercontent.com/shineofrider/archivia-bollette/main/compose.yaml
4. Nome progetto: archivia-bollette.
5. Seleziona il progetto e fai Edit. Nel campo Environment incolla i parametri di .env.example e compila almeno IMAP_USERNAME e IMAP_APP_PASSWORD. Lascia IREN_AUTOMATION_ENABLED=false finché non hai verificato l'accesso al portale.
6. In Files seleziona il progetto e premi Check, poi Up.
7. Controlla Tools → Logs per verificare l'avvio.

La cartella ./data è relativa alla directory Compose gestita dal plugin e conserva SQLite e il profilo browser Iren. Il volume PDF è già impostato sul percorso OMV fornito. Il servizio crea automaticamente anche la sottocartella Acqua.

### Pubblicazione iniziale e GHCR

La GitHub Action pubblica ghcr.io/shineofrider/archivia-bollette. Al primo rilascio, apri il package nella scheda Packages su GitHub e verifica la visibilità. Se privato, vai in Package settings → Change visibility → Public, così OMV può scaricare l'immagine senza credenziali. La visibilità del package è separata da quella del repository:
https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility

### Aggiornamenti automatici del container

1. In Services → Compose → Schedule crea un job.
2. Seleziona Maintenance e abilita Update.
3. Nel filtro indica archivia-bollette per non aggiornare gli altri container.
4. Pianifica una volta al giorno o alla settimana.

OMV scaricherà l'immagine più recente e ricreerà il container se era in esecuzione. Per l'aggiornamento manuale: Files → Pull, poi Up. Documentazione:
https://wiki.omv-extras.org/doku.php?id=omv8:omv8_plugins:docker_compose

## Gmail

Nel campo Environment OMV:

    IMAP_USERNAME=indirizzo@gmail.com
    IMAP_APP_PASSWORD=password_app_google

L'app usa IMAP TLS e non richiede Gmail API. Se l'account non consente password per app, si dovrà aggiungere OAuth2 per IMAP. Non usare la password principale.

## Home Assistant

1. Crea un'automazione con trigger Webhook.
2. Genera un ID casuale e lascia attivo Only accessible from the local network.
3. Adatta il modello [home-assistant/automation.yaml](home-assistant/automation.yaml) usando il tuo `webhook_id`. Se aggiorni l'automazione esistente, mantieni il suo ID webhook.
4. In **Strumenti per sviluppatori → Azioni** cerca `notify.mobile_app_` e sostituisci `notify.mobile_app_sostituisci_con_il_tuo_dispositivo` con l'azione del tuo telefono. Il telefono deve essere registrato nell'app Companion e avere le notifiche abilitate. [Documentazione dell'app Companion](https://companion.home-assistant.io/docs/notifications/notifications-basic/)
5. Se configuri un nuovo webhook, copia il suo URL in `HA_WEBHOOK_URL` nel campo Environment OMV.

Il modello crea una notifica persistente e una push raggruppata nell'app Companion. La push mostra il fornitore e lo stato, con importo, scadenza e periodo di fatturazione quando disponibili. La notifica persistente include anche la data di emissione e il numero fattura se rilevati.

### Alperia

Per ogni nuovo PDF allegato, il servizio legge il riepilogo della bolletta e invia i dati disponibili nei campi JSON già usati dall'automazione.

| Dato nel PDF | Campo JSON | Esempio |
|---|---|---|
| Totale da pagare | `amount` | `42,30 €` |
| Termine di pagamento | `due_date` | `24/04/2027` |
| Data di emissione | `issue_date` | `04/04/2027` |
| Numero della fattura elettronica | `invoice_number` | `AEL0000000123` |
| Periodo di competenza della bolletta | `billing_period`, `billing_period_description` | `2027_03`, `marzo 2027` |

Il servizio riutilizza il testo estratto da pypdf durante la validazione del PDF. L'immagine Docker installa anche fontTools per leggere i caratteri incorporati. Se un dato manca, il servizio omette il relativo campo e archivia comunque il PDF valido. Il campo `period` resta legato al nome del file, anche quando il servizio usa il mese dell'email. Un duplicato SHA-256 già presente in archivio non genera una nuova notifica.

## IrenYou: accesso e sincronizzazione fatture

L'email Iren è soltanto il segnale che avvia il controllo del portale. L'email non deve contenere importo o numero fattura.

Il browser segue i percorsi verificati:

1. https://clienti.irenyou.gruppoiren.it/login
2. Accesso con email e password tramite il pulsante ACCEDI.
3. https://clienti.irenyou.gruppoiren.it/area-riservata/home
4. https://clienti.irenyou.gruppoiren.it/area-riservata/spese
5. Selezione della singola fattura, apertura del dettaglio e menu Azioni → Scarica Bolletta.

### Primo avvio: inizializzazione dello storico

Al primo accesso il programma legge tutte le fatture visibili nella sezione Spese e le ordina in base alla data di scadenza, dalla più recente alla più vecchia. Scarica soltanto la prima (la più recente) e registra le altre nel database SQLite con stato historical, senza scaricarle.

La fattura più recente viene registrata come pending fino al completamento del download; dopo aver archiviato il PDF diventa downloaded. Se il download fallisce, rimane pending e potrà essere ritentato.

### Controlli successivi

A ogni nuova email Iren:

- legge nuovamente l'elenco delle fatture visibili;
- confronta l'identificativo della scheda fattura con quelli già registrati in SQLite;
- ignora le fatture in stato historical o downloaded;
- scarica soltanto quelle nuove o rimaste pending dopo un errore;
- salva nel database importo, scadenza, data di emissione e numero fattura quando rilevati dal portale.

La chiave di confronto è l'identificativo mostrato nella scheda dell'elenco; il numero fattura formale riportato nel dettaglio viene salvato separatamente. L'ordinamento iniziale usa la scadenza, perché è il dato cronologico visibile nell'elenco. Non si basa sull'ordine delle email.

Configurazione Environment:

    IREN_AUTOMATION_ENABLED=true
    IREN_USERNAME=indirizzo_email_iren
    IREN_PASSWORD=password_iren
    IREN_LOGIN_URL=https://clienti.irenyou.gruppoiren.it/login
    IREN_BILLS_URL=https://clienti.irenyou.gruppoiren.it/area-riservata/spese

Lascia vuoti i selettori personalizzati finché il riconoscimento automatico non viene verificato. In presenza di OTP/CAPTCHA/MFA il sistema si ferma e notifica, senza tentare di aggirare le protezioni.

## Umbra Acque: download dal link email

Umbra Acque invia una notifica all'indirizzo no-reply@umbraacque.com con oggetto che inizia con "My Umbra Acque: nuova bolletta web ". L'email contiene il link diretto al dominio HTTPS bollettainterattiva.umbraacque.com.

Il flusso previsto è:

1. Riconoscere mittente e prefisso dell'oggetto.
2. Estrarre dal corpo email il link HTTPS che punta esattamente a bollettainterattiva.umbraacque.com. Il link contiene un identificativo opaco della fattura: non viene scritto nei log.
3. Aprire il link con Chromium/Playwright.
4. Se compare il tutorial iniziale a schermo intero, cliccare automaticamente su "Clicca qui per chiudere il tutorial e visualizzare la tua bolletta" (senza selezionare "Non mostrare più").
5. Se compare il banner cookie, aprire il link "clicca qui" alle preferenze. Per il Cookiebot mostrato dal portale, cliccare il comando di opt-out "Rifiuta" tramite il selettore ufficiale di Cookiebot; questo mantiene solo i cookie necessari e rifiuta Preferenze, Statistiche e Marketing. Se il link porta alla pagina Privacy o apre una nuova scheda, chiudere la scheda delle preferenze e riaprire il link originale della fattura dopo aver salvato il rifiuto. Non cliccare "Accetta tutti", "Accetta selezionati" o "Chiudi". Se non trova un comando di rifiuto chiaro, il programma si ferma e salva screenshot e testo in /data/tmp/umbra-cookie-preferences.png e .txt. Dopo il rifiuto esplicito, il banner separato del portale fatture può rimanere visibile: su esplicita autorizzazione dell'utente, il servizio non lo chiude né interagisce con esso, ma continua verso il pulsante di download. Se il banner impedisce materialmente il download, Playwright segnala l'errore e vengono salvati screenshot e testo diagnostici. Il file /data/tmp/umbra-consent-state.txt contiene soltanto nomi e domini dei cookie e nomi delle chiavi localStorage/sessionStorage; i valori dei cookie e i token del link fattura non vengono salvati.
6. Attendere il comando "Scarica la tua bolletta in pdf" e intercettare il download.
7. Verificare che il file scaricato sia un PDF.
8. Leggere periodo, numero fattura, importo e scadenza dalla pagina e, se necessario, dal PDF.
9. Archiviare in /archive/Acqua con il nome bimestrale e inviare la notifica Home Assistant.

### Nome del PDF bimestrale

Il portale mostra l'intervallo di fatturazione, non necessariamente i due mesi da usare nel nome. Quando la data finale cade nei primi 15 giorni del mese successivo, quel mese viene considerato come data di chiusura/lettura e non come ulteriore mese di competenza.

Esempio della schermata: dal 12/08/2026 al 08/10/2026. I mesi principali sono agosto e settembre 2026, quindi il file viene salvato come:

    Acqua/26_08-09.pdf

Il servizio cerca il «Periodo di riferimento» o il «Periodo di fatturazione» nella pagina e nel PDF. Riconosce anche il formato precedente «dal … al …» quando manca un intervallo con etichetta. Se il periodo è ambiguo o non corrisponde a due mesi di competenza, l'archiviazione resta in errore e viene ritentata secondo `UMBRA_RETRY_SECONDS`. Home Assistant riceve l'avviso al primo riscontro e quando cambia il motivo dell'errore.

### Configurazione

Non servono username o password Umbra Acque: il link contenuto nell'email porta direttamente alla fattura. Per prudenza l'automazione parte disabilitata; dopo la scansione email, abilitarla nel campo Environment di OMV:

    UMBRA_AUTOMATION_ENABLED=true
    UMBRA_DEBUG_SCREENSHOT=true

Per abilitare il blocco selettivo delle risorse di tracciamento osservate impostare anche:

    UMBRA_BLOCK_TRACKING=true

Quando attivo, il browser blocca solo:
- api-headlight.doxee.com (invio eventi Doxee Headlight);
- matomo.doxeeplatform.com (Matomo);
- media-platform.doxee.com/static/matomo/ (inizializzazione Matomo);
- il file esatto FingerprintJS 3.0.6 su jsDelivr.

Non vengono bloccati il dominio della bolletta, le librerie generiche dei CDN, il widget Genesys, Cookiebot o Google Tag Manager. Quest'ultimo resta consentito perché nella diagnostica è stato osservato il caricamento dello script, ma non una successiva trasmissione analytics/ads. I blocchi vengono registrati nei log e nel campo blocked_requests della diagnostica JSON in caso di errore. La variabile è disattivata per default: attivarla esplicitamente dopo il Pull/Up.

Per i successivi utilizzi si può lasciare UMBRA_DEBUG_SCREENSHOT=false. In caso di errore, quando il debug è attivo vengono salvati /data/tmp/umbra-error.png e /data/tmp/umbra-error.txt. Viene inoltre creato /data/tmp/umbra-network-diagnostic.json con inventario aggregato delle richieste di rete: host, percorso redatto, tipo risorsa, metodo, stato HTTP, richieste fallite, nomi cookie e domini, host di script/iframe. Non vengono salvati query string, fragment, header, corpi delle richieste/risposte, valori dei cookie o testo della bolletta. Gli identificativi lunghi nei percorsi vengono oscurati. La diagnostica serve a identificare eventuali analytics, pixel e servizi terzi prima di decidere se bloccarli; in questa fase non viene bloccato automaticamente alcun dominio.

Il link email è un riferimento di accesso alla fattura: non copiarlo nei log, non pubblicarlo e non condividerlo.

## Dati e backup

- data/bollette.sqlite3: registro email, documenti, stato della baseline Iren e storico delle fatture Iren.
- data/tmp/iren-profile: eventuali cookie/sessioni IrenYou.
- data/tmp: file temporanei e screenshot diagnostici Umbra Acque (i link di accesso non vengono conservati nel database).
- Cartelle Corrente, Gas e Acqua: bollette PDF.

Includere data/ e la cartella Bollette nei backup. Non pubblicare mai credenziali, database o profilo browser.

## Test su Gmail (senza cancellare o modificare email)

Il servizio continua a cercare sia email lette sia non lette nella cartella IMAP configurata, nella finestra degli ultimi 730 giorni. Il database SQLite impedisce di archiviare di nuovo i messaggi già completati.

Per verificare il riconoscimento senza produrre effetti:

1. In OMV → Services → Compose → Files → archivia-bollette → Edit, nel campo Environment imposta:

       TEST_MODE=scan
       TEST_PROVIDER=alperia
       TEST_UID=
       TEST_FORCE_REPROCESS=false

2. Salva e ricrea il container con Up.
3. Apri Logs. La modalità scan non archivia file, non invia notifiche e non avvia Playwright.

Per provare una singola email:

       TEST_MODE=process
       TEST_PROVIDER=alperia
       TEST_UID=UID_LETTO_NEI_LOG
       TEST_FORCE_REPROCESS=false

Per Iren usare TEST_PROVIDER=iren e l'UID della notifica Iren. Il test process esegue l'accesso al portale se IREN_AUTOMATION_ENABLED=true e può archiviare realmente i PDF.

Per Umbra Acque usare TEST_PROVIDER=umbraacque e l'UID della mail con oggetto My Umbra Acque. Con TEST_MODE=scan il log indica link_portale=True/False senza mostrare il link completo. Per il download reale impostare UMBRA_AUTOMATION_ENABLED=true e poi usare TEST_MODE=process con l'UID preciso: il PDF viene scaricato e archiviato in Acqua.

Per testare soltanto la notifica Home Assistant senza scaricare o archiviare documenti, impostare:

       TEST_MODE=notify
       TEST_PROVIDER=iren
       TEST_UID=
       TEST_FORCE_REPROCESS=false

La modalità invia una sola notifica di esempio per avvio del container, con importo 28,16 €, scadenza 24/11/2026, data emissione e numero fattura. Non si collega a Gmail, non avvia Playwright, non modifica SQLite e non crea PDF. Dopo il test ripristinare TEST_MODE=off (altrimenti un successivo riavvio ripeterà la prova). Se HA_WEBHOOK_URL non è configurato o il webhook risponde con errore, il test viene considerato non riuscito e il log segnala il problema.

Per richiedere un singolo tentativo forzato anche su un messaggio già completato o in attesa del retry, impostare TEST_FORCE_REPROCESS=true. La forzatura viene concessa una sola volta per UID durante l'avvio corrente del container; per un ulteriore tentativo, riavviare il container mantenendo la modalità process. La deduplicazione SHA-256 resta attiva.

Terminata la prova, ripristina sempre:

       TEST_MODE=off
       TEST_PROVIDER=all
       TEST_UID=
       TEST_FORCE_REPROCESS=false

Non eliminare data/bollette.sqlite3: contiene lo storico e lo stato di elaborazione.

## Test automatici del codice

In un ambiente virtuale Python 3.12:

    python -m pip install -r requirements.txt pytest
    python -m pytest -q
