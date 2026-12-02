# Archivia Bollette

- Usa Python 3.12 ed esegui `python -m pytest -q` dalla radice. Per le verifiche locali usa fixture sintetiche e file temporanei.
- Preserva il Compose OMV, i volumi `/data` e `/archive`, le variabili d'ambiente esistenti, i dati SQLite e la deduplicazione SHA-256.
- Mantieni i nomi base `YY_MM.pdf` per Alperia e Iren, `YY_MM-MM.pdf` per Umbra Acque e il suffisso di collisione per PDF diversi con lo stesso nome.
- Tieni fuori da Git credenziali, URL webhook, link fattura, PDF, email, database, profili browser e diagnostica reale.
- Push, pubblicazione su GHCR e modifiche allo stack OMV richiedono autorizzazione esplicita. Un push su `main` può aggiornare il tag `latest` usato da OMV.
