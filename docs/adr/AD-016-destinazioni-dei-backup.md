# AD-016: Le destinazioni dei backup: una per istanza, una predefinita per server, e il centrale che sa dove sono

Stato: **deciso** (risposte di Carlo del 25/11/2026 in §10). Risponde alle domande di UX-016 §12 (seconda versione, le scelte di Carlo del 23/11/2026). È la condizione che UX-016 pone prima della build.

Il codice è stato letto alla revisione `d6e8fee` (`carlo_dev_2026`). Le misure di questo documento vengono dal codice. Dove un numero è un'ipotesi lo dice, e i numeri delle macchine vere arrivano con la fetta 0.

Le regole di AD-017 e AD-018 valgono e qui non si ripetono. Le più toccate sono tre:
- la macchina non chiama mai il centrale;
- un dato del fornitore non compare dalla parte del cliente (`customerview`);
- REST `/api/v1` e MCP vanno sempre insieme.

Origine: Carlo, 23/11/2026, sul dialogo «Carica un backup» (5502). «i backup dovrebbero essere su una cartella unica… se dovesse andare giù il server i backup restano», poi «va in base ad ogni istanza/server, perché ogni volta che faccio il backup deve andare da qualche parte». Risposte del 23/11: D1-D7, D-N1…D-N5 di UX-016 §20. Non ci sono `TS-NNN` né `T<n>`/`HT<n>`.

## 0. Il problema e il costo, in numeri

**Com'è oggi.** Una destinazione è di una macchina o di un workspace e sta in `destinations.yaml` della macchina (600). Per ogni destinazione il file tiene impostazioni, segreti e la chiave `opk1-…`. Ogni copia è cifrata qui (`pullcrypto.encrypt_file`, AES-256-GCM a blocchi, l'ultimo marcato) e va in `<path>/<server>/<role>/<backup>.ocpf`. La scelta della destinazione sta nel **passo di backup della pianificazione** (`BackupStep.destination`, `schedules.yaml`), non nell'istanza.

| Cosa | Quanto | Fonte |
|---|---|---|
| Dove sta la scelta della destinazione | nel passo di backup di `backup.<server>.<role>`: spegnere i backup automatici toglie la scelta (`backup_schedule_save`, `data.pop("backup")`) | `app.py` ≈ 15232 |
| Letture di `BackupStep.destination` | 17, in 3 file (pianificazione, scheda Backup, mappa, «Copie in…», pagina Destinazioni) | `grep` |
| Punti che fanno un backup nella cartella di un'istanza | 8 chiamate di `backup_into` e 6 di `backup_before_update`, in 6 file. **Solo 1** (la pianificazione) copia fuori sede | `grep` |
| Dove gira la copia di oggi | dentro il job della pianificazione, che tiene il lock dell'istanza: 6 GB a 20 MB/s sono ≈ 5 min di istanza occupata dopo il backup, e il Git pull della stessa pianificazione aspetta | `schedules.py` 560-573, `jobs.py` 270 |
| Spazio della copia | una copia cifrata temporanea accanto al backup: per qualche minuto il disco dei backup tiene il file due volte | `destinations.upload` |
| Il nome della macchina nella copia | **assente**: due macchine con un server dello stesso nome e la stessa cartella si scrivono e si ruotano a vicenda | `instance_folder` |
| Chi sa leggere le copie se la macchina muore | nessuno, salvo chi ha salvato la chiave (`destination_key`) e le credenziali | `destinations.py` |
| rclone | non è fra le dipendenze del pacchetto (`control.in`): lo installa `provision.sh` | `packaging/` |
| Notte tipica | **ipotesi** UX-016: 12 produzioni, ≈ 16 GB a notte | UX-016 §20 |
| Lavoro stimato | ≈ 20 giornate in 9 fette, ognuna rilasciabile da sola (§9) | stima |

---

## AD-016: La forma

**Contesto.**
- D1: una predefinita per server (la macchina) e una scelta per istanza.
- D-N2: ogni backup di una produzione va fuori sede.
- D-N5: il centrale tiene, sigillate, le destinazioni di ogni macchina collegata.
- AD-017 mette dati, API, helper e backup sulla macchina, e pagine e liste nel centrale.
- AD-018 tiene i byte del cliente fuori dal VPS (18.7.1) e ha già il modello di «export interno solo per il collegamento» (`/api/identity/v1/export`).

**Opzioni considerate** (le scartate, con il motivo, sono in §11):
- A. **La macchina resta la sola che scrive e copia.** La scelta passa dalla pianificazione all'istanza (`destinations.yaml`). Ogni backup di una produzione entra in una coda di copia della macchina, fuori dal lock dell'istanza. Il centrale legge per collegamento un'istantanea delle destinazioni, chiavi comprese, e la usa solo quando la macchina non risponde: per elencare le copie e per passarle, il tempo di un job, alla macchina che ripristina.
- B. Il centrale fa le copie (le macchine gli mandano i backup).
- C. Un archivio unico per tutte le macchine (la prima versione di UX-016, scartata da Carlo).
- D. Il centrale che scarica, decifra e ricarica i byte di un ripristino.

**Decisione.** A, in nove parti (16.1-16.9).

**Motivazione.**
- 少: nessun meccanismo nuovo per i byte. Riusa `destinations.upload/rotate/fetch`, il `.ocpf` e `.omniacli-backups.json`. L'export interno è quello di AD-018 fetta 1, e le credenziali nel corpo di una richiesta sono quelle che la consegna già fa (`app.py` ≈ 26576).
- 美: la macchina che fa il backup è quella che lo copia, come oggi. Il centrale fa quello che già fa per le identità.
- 軽: la copia non tiene l'istanza, il centrale spento non ferma nessuna copia (AD-017 17.4), e i byte non passano dal VPS (AD-018 18.7.1).

**Contratto d'invarianti** (quello che il codice di oggi presume e non controlla):

| Invariante | Vale? |
|---|---|
| **Unicità**: `<path>/<server>/<role>/<file>` è di una sola macchina | **No**. I nomi dei server sono unici per macchina, non fra macchine: AD-018 ha trovato W con lo stesso nome su lab3 e lab4. La rotazione di una macchina può cancellare le copie dell'altra. Vincolo 8.4: ogni copia porta l'id della macchina (cifrato), e si ruota solo una copia di questa macchina |
| **Completezza**: un file col nome finale è una copia intera | **Non sempre**. S3 pubblica solo a caricamento finito. Su SFTP/FTP un rclone vecchio (1.53 di Ubuntu 22.04) scrive in place, e un'interruzione lascia un pezzo col nome giusto. La decifratura lo scopre (ultimo blocco marcato), l'elenco no. Vincolo 8.3: la copia è presente solo con i suoi fatti, scritti per ultimi |
| **Ordinamento**: le copie arrivano nell'ordine dei backup | **No**: la coda può copiare un backup delle 15 dopo uno delle 16. La rotazione legge la data dal nome (`STAMP`), non dal momento della copia: vale |
| **Reversibilità**: una copia fatta resta | **No**. Il fornitore o il cliente (la sua Dropbox) cancella quello che vuole. L'elenco della destinazione è la verità sulla presenza, la ricevuta dice solo tentativi ed errori |
| **Proprietà del dato**: `destinations.yaml` della macchina è la fonte | **Sì**, e resta così: l'istantanea del centrale è una copia, mai riscritta sulla macchina, mai letta dalla macchina |
| **Cardinalità**: le copie di un'istanza sono limitate | **Sì** per automatici (7+4+12), prima di un aggiornamento (3) e caricati (30 giorni). **No** per i backup a mano: oggi non ruotano nemmeno sulla macchina. Va deciso (§10.2) |
| La chiave di una destinazione non cambia | **Per nome sì, nel tempo no**: una destinazione cancellata e rifatta con lo stesso nome ha un'altra chiave, e le copie di prima non si leggono più. Il centrale tiene le chiavi superate (16.4) |

**Tracciabilità.** UX-016 §12 (domande 1-5) e §20 (D1-D7, D-N1…D-N5); AD-017 17.2, 17.4, 8.4; AD-018 18.6.5, 18.7.1, fetta 1.

### 16.1: Dove sta la scelta: la predefinita del server e quella dell'istanza

**Decisione.** In `destinations.yaml`, accanto alle destinazioni:
- `default`: il nome di una destinazione **della macchina** (mai di un workspace), oppure niente. Porta `since`, il momento della scelta.
- `instances`: `{<server>/<role>: {destination, since}}`, solo per le istanze che **non** seguono la predefinita. Un'istanza assente segue la predefinita (D5): cambiare la predefinita sposta lei e non le altre (UX-016 §11).

**La destinazione effettiva** di un'istanza la dà una funzione sola della macchina, che usano tutti (coda, scheda, mappa, campanella, pagina Backup):
1. staging o test: nessuna (D-N3). Una staging è un server che il file delle staging conosce, come per la mappa;
2. altrimenti la scelta dell'istanza, se la destinazione esiste e l'istanza può usarla (della macchina, o di un workspace di cui il server è parte, come `Scheduler.destination`);
3. altrimenti la predefinita;
4. altrimenti nessuna, e la produzione è «da guardare» (D-N1).

**La migrazione.** Al primo avvio la macchina porta ogni `BackupStep.destination` non vuoto in `instances`, con `since` = adesso. Fino alla fetta 8 più 14 giorni continua a scrivere nel passo di backup la destinazione effettiva: il rilascio di prima si comporta uguale (§9, si annulla).

**Chi sceglie.**
- La predefinita: un admin della macchina (P1, P1b), dalla pagina Destinazioni.
- Un'istanza: chi oggi cambia i suoi backup automatici (`backup_role`: admin per una produzione), fra le destinazioni di `destination_choices`.
- P2 vede «Predefinita del server» senza nome, e quelle del suo workspace.

**Scartate.**
- Lasciarla nel passo di backup: il backup a mano e quello prima di un aggiornamento non hanno una pianificazione, e spegnere gli automatici perderebbe la scelta.
- Un campo dell'istanza nel file dei server: le destinazioni e le loro scelte finirebbero in due file, e l'istantanea del centrale (16.4) dovrebbe leggerli tutti e due.
- Una predefinita del workspace: D-N4, no.

### 16.2: Ogni backup va fuori sede, e nessun aggiornamento lo aspetta (UX-016 §12.2)

**Decisione.** La copia non è più un passo del job che fa il backup. È un **job suo**, «Copia fuori sede di <file> in <destinazione>», sulla coda della macchina:
- **Un lock per macchina** (`_offsite`), non il lock dell'istanza. Una copia alla volta: 16 GB a 20 MB/s sono ≈ 14 minuti in fila, e la banda in uscita è una sola.
- **Chi entra in coda**: ogni file in una cartella di backup di una produzione, **fatto da questa macchina**, che non ha ancora la copia nella sua destinazione effettiva e che è nato dopo il `since` di quella destinazione. Così «dalla notte dopo» (D2) è una regola sola. «Fatto da questa macchina» lo dice la ricevuta che `backup_into` scrive (`backupcheck.record`); uno zip arrivato da un collegamento non ce l'ha. Entrano anche i caricati (16.8).
- **Chi la avvia**: un solo punto, non i 14 che fanno backup. Alla fine di ogni job che ha toccato una produzione (il momento `end` di `JobManager`, quello di `deploys.Recorder`), più un giro ogni 10 minuti e all'avvio, che recupera una copia persa a OmniaCLI fermo.
- **Il job che ha fatto il backup** finisce come prima. Nel log ha la riga «Copia fuori sede: job <id>» (e il link) oppure, senza destinazione, l'avviso «Nessuna copia fuori sede: …»: è il «⚠ con avvisi» di UX-016 §6.

**Il backup prima di un aggiornamento (la domanda 2): l'aggiornamento parte appena c'è il backup sulla macchina.** La copia va dopo, nel suo job. Esempio: `acme` da 6 GB, 4 aggiornamenti al mese, 5 minuti risparmiati per aggiornamento. Il prezzo è una finestra di ≈ 5 minuti in cui il backup di prima dell'aggiornamento è solo sulla macchina. Se la macchina muore lì, fuori sede c'è la copia della notte.

**Il backup automatico.** Anche lui passa dalla coda: il job della pianificazione non tiene più l'istanza durante la copia, e il suo Git pull non aspetta. Quello che UX-016 §6 chiede resta:
- la riga della pianificazione prende l'esito della sua copia, il peggiore dei due;
- la copia fallita manda «Se fallisce, avvisa» della pianificazione (il job della copia porta il suo `notify`);
- la voce entra nella campanella.

**La rotazione fuori sede** è quella della macchina, per tipo (D3), fatta dal job della copia dopo il caricamento:
- automatici: `rotation_kept` come oggi;
- prima di un aggiornamento: gli ultimi `KEEP_PRE_UPDATE` (3);
- caricati: 30 giorni;
- a mano e archivi: §10.2.

La rotazione gira anche nelle destinazioni di prima dell'istanza, finché la ricevuta le nomina e la destinazione esiste (UX-016 regola 7). Una macchina ferma non ruota niente (D3).

**Scartate.**
- La copia dentro il job che fa il backup: l'aggiornamento aspetta 5 minuti ogni volta, e un «Backup adesso» tiene l'istanza ferma per tutta la copia.
- Un aggancio nei 14 punti che fanno un backup: un 15° nuovo dimenticherebbe la copia.
- Copie in parallelo: stessa banda, nessun guadagno, e due cifrature temporanee sul disco.

### 16.3: La copia, i suoi fatti, la ricevuta

- **Il nome** resta `<path>/<server>/<role>/<file>.ocpf`, e per i caricati `<path>/_uploads-<tag>/<workspace>/<file>.ocpf` (`<tag>`: 16 cifre esadecimali di uno SHA-256 dell'id della macchina, fetta 7). Niente nome della macchina in chiaro: la cartella si vede nella Dropbox del cliente.
- **I fatti** sono un file accanto, cifrato con la stessa chiave, con un suffisso che **non** finisce in `.ocpf` (l'elenco del rilascio di prima non lo deve contare come una copia). Contengono:
  - l'**id della macchina**: un id casuale stabile, nuovo, nel suo stato e nel purge, che non cambia con il nome;
  - server, ruolo, workspace, tipo, momento del backup, SHA-256 e dimensione;
  - versione di Odoo, database, moduli installati, allegati sì o no: quello che `dump_info` legge oggi dal dump.

  Si scrivono **dopo** la copia: una copia è presente solo con i suoi fatti. Una copia senza fatti è un caricamento interrotto, che la rotazione toglie. Fanno eccezione le copie nate prima di questo AD, riconosciute dalla data nel nome.
- **La ricevuta** sta in `.omniacli-backups.json`, accanto allo SHA-256: per ogni destinazione `tried`, `copied`, `error`, e il segno «fatto qui». Serve alla coda e ai messaggi, non alla presenza (contratto, reversibilità). Quando il file locale sparisce sparisce anche lei (`backupcheck.save`). Di una copia rimasta solo fuori sede si sa quello che dicono l'elenco (data della destinazione) e i fatti.
- **Spazio**: prima di cifrare, la coda controlla che il disco dei backup abbia la dimensione del file più 1 GB. Altrimenti la copia non parte, con il motivo, ed è «da guardare».

### 16.4: Cosa sa il centrale (domande 1 e 5 di UX-016 §12)

**Decisione.**
1. **Un export interno sulla macchina**, `GET /api/offsite/v1/snapshot`, come `/api/identity/v1/export`:
   - risponde solo al collegamento con ruolo admin (dopo `X-OmniaCLI-Role-Cap`), mai a una persona, a un token, a un ambito delegato;
   - `Cache-Control: no-store`, ogni lettura nel registro con `on_behalf`;
   - il proxy `/links/<m>/…` lo rifiuta con 404, come `api/identity/` e `api/pages/`.

   Contiene l'id della macchina e le destinazioni intere (impostazioni, segreti, chiave). Contiene la predefinita, le scelte delle istanze e l'inventario delle istanze (server, ruolo, workspace, produzione o staging, versione di Odoo). Non elenca le copie.
2. **Interruttore per collegamento, spento di default** («Tieni qui le destinazioni di <m>…», Collegamenti, conferma con il nome, REST e MCP insieme, nel registro). È il «per ber e ridix si richiede prima» di Carlo: si accende su lab1 e lab2 subito, sulle macchine dei clienti dopo il loro sì. Spento, il file sul centrale si cancella.
3. **Quando si rilegge.** `/api/info` dice in più `offsite_revision`, un hash di predefinita, scelte e destinazioni, senza segreti: un'aggiunta dentro `agent_api` 4 (AD-017 17.2), come `panel`. Il centrale lo legge già ogni 10 minuti e rilegge l'istantanea quando cambia, e subito dopo una scrittura riuscita che passa dal collegamento su destinazioni o scelte (come la rilettura di AD-018 fetta 2). Il ritardo massimo è quindi 10 minuti. Esempio: una destinazione creata sul pannello di lab1 alle 02:55, lab1 che muore alle 03:00, il centrale che non la conosce. Per quel caso c'è la rete: aggiungere la destinazione a mano con la sua chiave (oggi `destination_save` accetta la chiave data).
4. **Le chiavi che cambiano.** Il centrale non sostituisce: tiene ogni coppia (destinazione, chiave) che ha visto, con l'impronta e l'ultima volta che l'ha vista.
   - Una chiave superata di una destinazione **della macchina** resta **finché una copia nel suo posto può
     servirle** (deciso il 30/11/2026, con la risposta 2 di Carlo: i backup a mano e gli archivi fuori sede non si
     cancellano mai, quindi nessun tempo fisso la limita; prima era «13 mesi»). Come si sa: l'istantanea dice per ogni
     destinazione la nascita della copia più vecchia del suo elenco (`places`, dai timbri dei nomi, chiunque l'abbia
     fatta, dall'elenco in memoria della macchina; nessuna attesa). Tutte le copie fatte con quella chiave sono nate
     prima che fosse superata (il momento, dall'orologio della macchina): la chiave resta finché nel posto c'è una
     copia nata allora o prima; se ne va quando il posto non ha copie o solo copie nate dopo. Resta finché nessuno
     elenca il posto per il centrale (la destinazione tolta sulla macchina) o il suo elenco non è letto. Il limite è
     il numero di volte che una destinazione si rifà, più lo spegnimento, il collegamento tolto o rivolto a un'altra
     macchina, e la revoca di un workspace.
   - Una destinazione **di un workspace** che sparisce dall'istantanea (il cliente l'ha tolta, o il workspace è stato consegnato) si cancella subito, credenziali e chiave: è una revoca del cliente.
   - Una copia che non si decifra con la chiave di adesso si prova con le superate dello stesso posto (tipo, host o bucket, cartella), dalla più nuova.
5. **Dove e come.** `machine-destinations/<link>.json` (600, cartella 700), in un nuovo slot del backup cifrato del centrale (AD-017 17.4.3) e nel purge. Mai in un modello di pagina, in una risposta, in un registro. **«Sigillata» si legge così**: il file non si legge da nessuna API e viaggia solo dentro il backup cifrato. Non lo cifro sul centrale, per la ragione di AD-018 18.6.5: la chiave starebbe accanto, e accanto ci sono già i token admin di ogni macchina. La lettura più forte è §10.1.
6. **Le destinazioni del workspace (domanda 5).** Il centrale le conosce, nella stessa istantanea e con lo stesso interruttore: il ripristino a macchina ferma non chiede la chiave al cliente. Se il cliente non lo accetta: §10.3.

**Scartate.**
- La macchina che spinge le sue destinazioni al centrale: chiamerebbe il centrale.
- Leggere `destinations.yaml` con la shell del collegamento: nessun registro, nessun limite.
- L'istantanea tenuta sulle altre macchine (lab2 che sa di lab1): i segreti di tutti su tutte.

### 16.5: La pagina Backup e le copie fuori sede

- **Macchina che risponde.** `/api/backups` aggiunge `places` a ogni riga (UX-016 §11).
  - La macchina legge ogni destinazione usata **una volta**, con un elenco ricorsivo. Lo tiene 10 minuti in memoria e lo rinnova in background: una richiesta non aspetta mai rclone.
  - Senza elenco pronto, la pastiglia è «…»; una destinazione che non risponde entro 5 s è la sua riga «non risponde».
  - Le copie della destinazione senza un file locale diventano righe con «Macchina» assente e «Riporta qui» (16.6).
  - Si considerano solo le cartelle delle istanze di questa macchina, e la rotazione legge i fatti solo dei candidati alla cancellazione, mai di tutte le copie.
- **P2**: i nomi delle destinazioni del server diventano «Fuori sede», senza percorso. Lo fa la macchina (`customerview`), non il centrale.
- **Macchina che non risponde** (lista del centrale scaduta, 5 s), con l'interruttore acceso:
  - il centrale elenca lui le destinazioni dell'istantanea, una sola volta per destinazione, in parallelo, 5 s ciascuna;
  - prende le cartelle `<server>/<role>` dell'inventario di quella macchina e le copie che hanno i fatti;
  - ne fa righe «Macchina ?» con «Scarica» e «Ripristina in un'istanza nuova…», niente Elimina.

  **Nessuna cache sul centrale** (AD-017 8.4): ogni apertura rilegge, e le righe della macchina ferma arrivano dopo quelle delle altre. I fatti si leggono solo quando servono (piano, scarico) e lì si controlla che l'id della macchina sia quello dell'istantanea. Solo P1 vede queste righe.
- **Scarica a macchina ferma**: il centrale legge la copia con rclone e la decifra **mentre la manda**, blocco per blocco, senza nessun file sul suo disco. Se l'ultimo blocco non si apre la connessione si chiude a metà e il browser dà un download fallito, mai un file «completo». È il solo caso in cui dei byte passano dal centrale: li chiede una persona per sé, non è un ripristino.

### 16.6: Il ripristino su un'altra macchina (domanda 3 di UX-016 §12)

**Decisione: la macchina che riceve legge la destinazione, con le impostazioni e la chiave che il centrale le dà per quel job.**
1. **Il piano** (P1, dialogo di UX-016 §8). Il centrale apre i fatti della copia (pochi KB) e li manda alla macchina scelta, dentro una richiesta interna solo per il collegamento admin. La macchina fa il piano di oggi (`restore_new`, prova a vuoto) **dai fatti**: versione, moduli, spazio, che ora conta anche la copia cifrata temporanea. Zero byte nell'area di import, in < 3 s.
2. **Crea.** La stessa richiesta senza prova a vuoto porta nel **corpo** la destinazione intera (come i segreti della consegna, `app.py` ≈ 26576).
   - La macchina la tiene **solo nella memoria del job**: mai in `destinations.yaml`, mai nel log, a rclone come oggi nell'ambiente di un comando.
   - Il primo passo «Porta il backup da <destinazione>» scarica nell'area di import del workspace scelto su quella macchina, decifra e controlla lo SHA-256 contro i fatti; poi i passi di oggi.
   - Nel registro: sul centrale chi l'ha chiesto e da quale macchina viene la copia; sulla macchina che riceve il collegamento, `on_behalf`, la destinazione e il file.
3. **Ripresa**: dentro il job, con i tentativi di rclone. Se la macchina che riceve si riavvia, il job fallisce con «Riprova dal centrale»: la credenziale non c'è più, ed è voluto.
4. **Macchina della copia che risponde**: stesso percorso, dalla destinazione e mai da macchina a macchina. Un backup che è solo sulla macchina (nessuna destinazione) non si ripristina altrove: l'opzione è spenta con il motivo.
5. **Stessa macchina** («Riporta qui», o il ripristino di un backup uscito dalla rotazione locale): `destinations.fetch` di oggi, dalla destinazione della ricevuta o dell'elenco, non da quella della pianificazione (`remote_of`).
6. **Il workspace** sulla macchina che riceve lo sceglie P1. L'istanza nuova è di quel workspace, come oggi.

**Scartate.**
- Il centrale che scarica, decifra e carica a pezzi (la route di 5502): 6 GB passano due volte dal VPS, contro AD-018 18.7.1, e il VPS diventa un nastro.
- Copiare la destinazione di lab1 in `destinations.yaml` di lab2: le credenziali di un cliente restano su una macchina che non è sua.

### 16.7: La prima domenica del mese dalla copia (domanda 4 di UX-016 §12)

- La prova settimanale di oggi (`verify_weekday`, `backupcheck.verify`) la prima domenica del mese diventa la prova **dalla copia** (D6): un job sull'istanza, dopo che la copia di quella notte è riuscita.
- **Dove**: sulla stessa macchina, in una cartella 700 sul disco dei backup. Si scarica la copia di stanotte, si decifra (si tolgono i byte cifrati appena decifrati), si confronta lo SHA-256 con la ricevuta del file locale, poi `verify_backup` come oggi, e si cancella.
- **Spazio**: copia cifrata più decifrata, poi lo spazio di `verify_backup`. Se non basta, la prova si fa sul file locale come le altre domeniche, il job finisce «⚠ con avvisi» e la produzione è da guardare.
- **Errore di decifratura o SHA-256 diverso**: il giro **fallisce come oggi**, con «Se fallisce, avvisa». È proprio il caso che questa prova deve trovare.
- **L'esito** va nella ricevuta (`verified`, con `from: <destinazione>`). Il `title` della pastiglia lo dice finché il file locale c'è.

### 16.8: Carica un backup

- Il file caricato resta **30 giorni** (D4, oggi `IMPORT_KEEP_DAYS` = 7) e va nella **predefinita** della macchina, in `_uploads-<tag>/<workspace>/` (la cartella dei caricati di quella macchina), con la stessa coda. Senza predefinita resta solo qui, e non è da guardare (non è il backup di una produzione).
- Fuori sede scade a 30 giorni dal momento della copia, l'ora che dice l'elenco della destinazione: mai dalla data nel nome (un backup del 2025 caricato oggi è di oggi; fetta 7). Elimina toglie le due copie (UX-016 §9.5), e fuori sede solo una copia con i fatti di questa macchina.
- 50 GB al massimo vogliono 50 GB in più per la cifratura temporanea: lo dice il controllo di spazio di 16.3. Il caricamento non si blocca mai per la copia.

### 16.9: Rispetto ad AD-017 e AD-018

- **Il contratto di versione.** Tutto quello che la macchina dice in più è un'aggiunta dentro `agent_api` 4: `places`, i campi della pagina Destinazioni e della scheda Backup, `offsite_revision`. **Niente numero nuovo.** Alzarlo farebbe tornare alle loro pagine, con la riga «aggiornala», le macchine a 3. I template del centrale mostrano un campo solo se il modello ce l'ha, come «Scarica» (AD-017 17.2). Le route nuove sono interne, come `/api/pages/*`, e una macchina vecchia risponde 404: per il centrale «la sua OmniaCLI è più vecchia», come `MAP_OLDER`.
- **I modelli delle pagine.** Destinazioni (classe B) e istanza (classe C) restano senza segreti, provato per valore (`test_the_class_b_models_carry_no_secret_value`); l'export di 16.4 non è un modello.
- **Modalità `agent`.** Coda, copie, rotazione e prova della domenica sono della macchina: girano col centrale spento (AD-017 17.4). Il centrale serve solo quando una macchina è ferma.
- **AD-018.** Le persone dei clienti vedono `places` già redatto dalla macchina, attraverso il centrale casa. Un workspace passato gestisce le sue destinazioni dalle pagine scritte dal centrale, che le salva sulla macchina. La consegna porta con sé le destinazioni del workspace e le scelte delle sue istanze, non la predefinita della macchina che consegna.
- **Spostamento (AD-014).** Un server spostato fa i backup sull'host. Se segue la predefinita, sull'host segue quella dell'host; una scelta di una destinazione del workspace viaggia con la `sync` di oggi. Le copie fatte dalla casa restano dove sono (regola 7).

---

## 8. Vincoli per il dev-lead

1. **Una sola funzione** dà la destinazione effettiva di un'istanza (16.1) e tutte la usano: coda, scheda, mappa, campanella, `/api/backups`, istantanea. Dopo la fetta 2, `grep` non trova più letture di `BackupStep.destination` fuori dalla migrazione.
2. **La copia non prende mai il lock di un'istanza.** Prova: un aggiornamento con backup prima parte e finisce mentre la copia del suo backup gira (UX-016 §18 criterio 3). Il tempo dell'aggiornamento si misura con e senza copia, al più +10%.
3. **Una copia è presente solo con i suoi fatti**, scritti dopo. Il suffisso dei fatti non finisce in `.ocpf`.
4. **La rotazione cancella solo copie con i fatti di questa macchina** (o nate prima di questo AD). Prova: due macchine con lo stesso server e la stessa destinazione, 0 copie dell'altra cancellate.
5. **L'elenco è la verità sulla presenza**, la ricevuta no. Elenco di una destinazione: una volta per destinazione, 10 minuti in memoria sulla macchina, mai atteso da una richiesta oltre 5 s. Nessuna cache sul centrale (AD-017 8.4). I fatti si leggono solo per piano, scarico e rotazione.
6. **Segreti.** Le credenziali di una destinazione stanno solo in `destinations.yaml` della macchina, in `machine-destinations/` del centrale e, il tempo di un job, nella memoria della macchina che ripristina. Un test cerca **per valore** password, token e chiavi di destinazione nei modelli, nelle risposte, nei log dei job e nei file della macchina che ripristina: 0. L'export di 16.4 e le richieste interne di 16.6 rispondono solo al collegamento admin, il proxy le rifiuta con 404, e ogni lettura e uso è nel registro con `on_behalf`.
7. **Mai un rifiuto per la copia**: un backup, un aggiornamento o un caricamento non si fermano mai per una destinazione mancante, piena o ferma (D-N1). La mancanza è un avviso nel job e una voce della campanella, mai una mail ogni notte.
8. **Riservatezza di P2**: nomi di macchine, del centrale, delle destinazioni del server e percorsi mai nel DOM o nel JSON (UX-016 §18 criterio 11), redatti sulla macchina.
9. **REST e MCP insieme** per: predefinita (scegli, togli), destinazione di un'istanza, lista con `places` (`list_backups`), interruttore per collegamento (16.4), ripristino da una copia su un altro server (sul centrale). Le route interne (export, piano e ripristino da destinazione) non hanno gemelli, come `/api/pages/*`.
10. **Registro (NIS 2)**, le voci di UX-016 §11, più ogni lettura dell'istantanea e ogni ripristino con credenziali passate.
11. **rclone** sta in `Recommends` del pacchetto. La pagina Destinazioni del centrale dice se manca: il centrale lo usa già per il suo backup (AD-017 fetta 7).
12. Purge: l'id della macchina e `machine-destinations/`. Niente file nuovi in `/etc`.

## 9. Piano a fette (ognuna si rilascia da sola e si annulla)

Il lab è quello di UX-016 §18:
- il centrale è il pannello locale dal worktree;
- le macchine sono lab3 e lab4;
- due SFTP di prova sulla rete `omnia-lab`: `sftp-a`, predefinita di lab3, e `sftp-ws`, del workspace `acme` di lab3;
- lab4 senza predefinita.

Mai su ber, ridix, inaria, odoo-test. lab1 e lab2 dopo il rilascio, per l'aspetto finale.

0. **Misura**, in sola lettura, su lab1, lab2 e il centrale di sviluppo, con il sì di Carlo per ogni macchina. Per ognuna: produzioni, destinazioni, chi ha una destinazione oggi, la dimensione dell'ultimo backup di ogni produzione (la notte vera contro i 16 GB dell'ipotesi), la velocità delle copie dai log dei job (le righe `--stats` di rclone), la versione di rclone (scrittura in place o no), server con lo stesso nome fra macchine.
   - *Stima*: 0,5 g.
1. **La scelta**: predefinita e istanza in `destinations.yaml`, la migrazione, la funzione della destinazione effettiva. La pagina Destinazioni con «Predefinita», «Rendi predefinita…» con la chiave mostrata prima, «Non è più predefinita…» e la `note-box`. «Copia fuori sede in» fuori da «Backup automatici». Le copie restano quelle di oggi (solo automatici), verso la destinazione effettiva.
   - *Prova*: UX-016 §18 criteri 1 e 2. Una produzione con «Copia anche in» di prima tiene la sua destinazione dopo la migrazione.
   - *Si annulla*: con il rilascio di prima, che legge `BackupStep.destination` ancora scritto (16.1).
   - *Stima*: 2 g.
2. **La coda**: ogni backup di una produzione, job suo sotto `_offsite`, avvio alla fine dei job e ogni 10 minuti, ricevute, controllo dello spazio, rotazione per tipo, avvisi nel job, i due tipi della campanella e della mappa. L'esito della copia nella riga della pianificazione.
   - *Prova*: criteri 3, 4 e 5. Il backup prima di un aggiornamento: l'aggiornamento finito prima della copia, misurato. OmniaCLI fermato a metà di una copia: al riavvio la copia riparte dal giro.
   - *Si annulla*: con il rilascio di prima. Le chiavi in più delle ricevute il codice di prima non le legge.
   - *Stima*: 3,5 g.
3. **Fatti e colonna Dove**: i fatti accanto alla copia, l'id della macchina, la rotazione che li rispetta, `places` in `/api/backups`, la colonna Dove, il filtro della testa, Elimina con la casella. Nella scheda Backup la lista con «Riporta qui» al posto di «Copie in…».
   - *Prova*: criteri 6, 10, 11 e 13 (500 backup, prime righe < 2 s). Due macchine con lo stesso server sulla stessa cartella: 0 cancellazioni sbagliate.
   - *Si annulla*: con il rilascio di prima, che non conta i fatti come copie (vincolo 3).
   - *Stima*: 3,5 g.
4. **Il centrale conosce le destinazioni**: l'export interno, `offsite_revision`, l'interruttore per collegamento, le chiavi superate, lo slot del backup cifrato.
   - *Prova*: acceso per lab3, una destinazione nuova su lab3 è sul centrale entro 10 minuti. Una destinazione rifatta con un'altra chiave tiene la vecchia, una del workspace tolta sparisce subito. Lo 0 segreti per valore del vincolo 6. `/links/lab3/api/offsite/…` dà 404. Spento, il file sparisce.
   - *Si annulla*: con l'interruttore, poi con il rilascio di prima.
   - *Stima*: 2,5 g. Si può fare in parallelo alle fette 2-3.
5. **Una macchina ferma**: righe del centrale dalle destinazioni, «Macchina ?», Scarica decifrato mentre arriva.
   - *Prova*: criterio 7 (`docker stop lab3`, entro 7 s, SHA-256 dello scaricato uguale ai fatti). Una copia accorciata a mano dà un download fallito. 0 file sul disco del centrale dopo lo scarico.
   - *Si annulla*: con il rilascio di prima del centrale.
   - *Stima*: 2,5 g.
6. **Il ripristino altrove**: il piano dai fatti, le credenziali nel corpo, il passo «Porta il backup da…».
   - *Prova*: criterio 8, con lab3 fermo e l'istanza su lab4 in funzione. Dopo il job, `destinations.yaml` di lab4 invariato byte per byte e 0 valori segreti di `sftp-a` nei file e nei log di lab4. Un riavvio di lab4 a metà: il job fallisce con «Riprova dal centrale».
   - *Si annulla*: con il rilascio di prima. Su lab4 resta solo l'istanza fatta.
   - *Stima*: 3 g.
7. **Caricamento**: 30 giorni, la copia nella predefinita, Elimina che toglie le due.
   - *Prova*: criterio 9.
   - *Si annulla*: con il rilascio di prima, che però cancella in locale i caricati con più di 7 giorni (le copie fuori sede restano): va detto nella nota di rilascio.
   - *Stima*: 1 g.
8. **La prima domenica**: la prova dalla copia, con il ripiego sul file locale per lo spazio.
   - *Prova*: criterio 12 con l'orologio di prova. Una copia con un byte cambiato: il giro fallisce e «Se fallisce, avvisa» parte una volta.
   - *Si annulla*: con il rilascio di prima (la prova sul file locale).
   - *Stima*: 1 g.

Totale ≈ 20 giornate (19,5). Le fette 1-3 (9 g) danno a Carlo «ogni backup va da qualche parte»; le 4-6 (8 g), «la macchina è morta, la rimetto su un'altra».

## 10. Da confermare con Carlo (la raccomandata per prima)

1. **Come è «sigillata» la copia delle destinazioni sul centrale.**
   - Raccomandata: **file 600 sul centrale, fuori da ogni API, dentro il backup cifrato** (16.4.5). Esempio: lab1 si ferma alle 03:00; alle 09:00 la pagina Backup mostra le sue 46 copie, e in 3 clic una è un'istanza su lab2, senza digitare niente. Chi ruba il disco del VPS ha le credenziali delle destinazioni, ma ha già i 7 token admin che leggono le macchine.
   - Alternativa: sigillata alla chiave pubblica del backup del centrale (AD-017 fetta 7), aperta con la passphrase da 30 caratteri solo quando una macchina è ferma. Protegge chi legge il file senza i token, che però stanno accanto. Al momento del guasto serve la passphrase: 1 campo in più, e senza di lei nessuna copia si vede.
2. **Quanto restano fuori sede i backup a mano e gli archivi** (oggi non ruotano nemmeno sulla macchina).
   - Raccomandata: **gli ultimi 5 per istanza**, come i 3 di prima di un aggiornamento. Esempio: `acme` da 6 GB, 2 backup a mano al mese: fuori sede 30 GB al massimo, invece di 144 GB dopo un anno.
   - Alternativa: restano finché la copia locale c'è, poi 30 giorni. Si cancellano da soli quelli che qualcuno ha tolto a mano, ma un backup a mano tenuto sulla macchina per un anno resta un anno anche fuori.
   - Alternativa: mai cancellati. Crescono senza limite (~144 GB/anno per `acme`).
3. **Le destinazioni del workspace del cliente nel centrale.**
   - Raccomandata: **sì, sotto lo stesso interruttore per collegamento** e con la cancellazione immediata quando il cliente le toglie (16.4.4). Esempio: `acme-shop` copia nella Dropbox di `acme` e lab3 muore: P1 la rimette su lab4 in 3 clic.
   - Alternativa: no. A macchina ferma serve che il cliente dia la chiave da 44 caratteri e il token della sua Dropbox, che si aggiungono a mano come destinazione: ore, se il suo tecnico non risponde.
4. **Il backup automatico che non aspetta la sua copia** (16.2).
   - Raccomandata: **sì**, e la riga della pianificazione prende l'esito della copia. Esempio: 12 produzioni alle 02:00, la copia di `acme` (6 GB) non tiene più l'istanza 5 minuti, e il Git pull della stessa pianificazione parte subito.
   - Alternativa: com'è oggi, la copia dentro il job della pianificazione. L'istanza resta occupata durante la copia, ma l'esito è un job solo.

### Le risposte di Carlo (25/11/2026)

1. **La copia delle destinazioni sul centrale:** file 600 fuori da ogni API, dentro il backup cifrato del centrale (la raccomandata).
2. **Backup a mano e archivi fuori sede:** **mai cancellati**, contro la raccomandata. La rotazione fuori sede non tocca i backup a mano né gli archivi: restano finché qualcuno non li elimina (Elimina con la casella «anche fuori sede», UX-016 §9.5). Il prezzo è scritto: ≈ 144 GB all'anno per un'istanza come `acme` (6 GB, 2 backup a mano al mese). Conseguenza per la build: la pagina Destinazioni e la campanella dicono quanto occupano i backup a mano fuori sede di ogni istanza, così chi paga la destinazione lo vede.
3. **Le destinazioni del workspace del cliente nel centrale:** sì, sotto lo stesso interruttore per collegamento, cancellate subito quando il cliente le toglie (la raccomandata).
4. **Il backup automatico che non aspetta la sua copia:** sì, la copia va nel suo job e la riga della pianificazione prende il suo esito (la raccomandata).

### La risposta di Carlo dell'01/12/2026

- **Gli archivi automatici fuori sede** (`scheduled_archive_`, l'archivio completo della pianificazione): **ruotano come
  gli altri backup automatici**, nella stessa rotazione dell'istanza, come già sulla macchina. La risposta 2 resta per
  quello che è fatto a mano: i backup a mano e gli archivi fatti a mano fuori sede non si cancellano mai.

## Com'è nel codice (fetta 1)

Fetta 1, «La scelta», sul ramo `ad016-s1-choice` da `131847a`.

- **Il file.** `destinations.yaml` tiene accanto a `destinations` le chiavi `default` (`{destination, since}`),
  `instances` (`{<server>/<role>: {destination, since}}`), `keys_shown` (per destinazione l'impronta, 16 caratteri
  dello SHA-256, della chiave mostrata: una destinazione rifatta con un'altra chiave torna «mai mostrata») e
  `migrated`. `save_destinations` le conserva, `save_choices` conserva le destinazioni; il file resta 600.
- **La funzione sola.** `destinations.effective(settings, instance)` dà destinazione e motivo (`test`, `staging`,
  `instance`, `default`, `none`) come 16.1. La usano la copia della pianificazione (`Scheduler.run`), la scheda Backup
  (`offsite_view`, `remote_of`), la mappa (`backup_of`), la pagina Destinazioni (`destination_rows`,
  `offsite_counts`), il rifiuto di Elimina, lo spostamento e la consegna. Le 17 letture di `BackupStep.destination`
  sono scese a quelle della migrazione e dello specchio (`schedules.migrate_offsite`, `mirror_offsite`), più
  `parse_schedule` e `schedule_to_dict` che lo scrivono, e `offsite_adopt`, che porta nelle scelte la destinazione
  del workspace di una pianificazione ricevuta da un'altra macchina (spostamento, consegna).
- **La migrazione** gira in `create_app`, dopo `scheduler.load()`, una volta: ogni `BackupStep.destination` non vuoto
  diventa la scelta della sua istanza (prima quella di `backup.<server>.<role>`), con `since` adesso. Il segno è
  `migrated`, scritto anche da ogni salvataggio delle scelte: da lì un passo di backup dice lo specchio, e rileggerlo
  come scelta inchioderebbe le istanze che seguono la predefinita.
- **Lo specchio** (`mirror_offsite`) riscrive in ogni passo di backup la destinazione effettiva (vuota per un test o
  una staging) all'avvio e dopo ogni cambio di predefinita, di scelta, di pianificazione. Il form «Copy also to» del
  rilascio di prima, disegnato da un centrale di quel rilascio, resta servito: `destination` e `destinations` in
  `backup-schedule` sono la destinazione effettiva se chi guarda può leggerne il nome; se la cambia, diventa la scelta
  dell'istanza. Lo stesso per una destinazione data a `POST /api/schedules/save` (uno script, la pagina
  Pianificazioni di un rilascio di prima); quella di un test o di una staging cade.
- **Chi sceglie.** `offsite_act` (pagine, REST, MCP): `default` solo `machine_admin` (mai un token di workspace, di CI
  o limitato a dei server); `instance` chi ha `backup_role`, fra le opzioni di `offsite_view`. Una persona di
  workspace legge «Predefinita del server» senza nome; una scelta fra quelle della macchina le arriva come «Una
  destinazione del server» (`*`), e così il registro del workspace («a destination of the machine»).
- **Route.** `POST /api/destinations/default`, `POST /api/servers/{server}/{role}/backup-destination` (in
  `WORKSPACE_ROUTES` e `capabilities.ROUTES` «backup»); REST `GET /api/v1/destinations`,
  `POST /api/v1/destinations/default`, `GET|POST /api/v1/instances/{server}/{role}/destination`; MCP
  `destinations_status`, `set_default_destination`, `instance_destination`, `set_instance_destination`. Registro:
  «default destination», «instance destination», più la riga d'azione di ogni POST.
- **Contratto.** Il modello della pagina Destinazioni prende `default` e `productions`, un'aggiunta in `agent_api` 4:
  il template li mostra solo se ci sono. Nessun segreto: `key_shown` è un sì o un no.
- **Prova.** `tests/test_offsite_choice.py` (7 test, rossi su `131847a`). Sul lab (lab3, lab4, `sftp-a` e `sftp-ws`
  usa e getta): «Copia anche in» impostata su 2026.1.5527 (`acme-odoo` → `sftp-a`, `acme-zipt` → `sftp-ws`), poi il
  codice nuovo: le due scelte migrate, i passi invariati; `sftp-a` predefinita (rifiutata prima di mostrarne la
  chiave), `acme-odoo` alla predefinita; tornati a 2026.1.5527, il rilascio di prima legge `sftp-a` e `sftp-ws` nei
  passi e il backup automatico di `acme-zipt` finisce in `sftp-ws`; di nuovo il codice nuovo, `acme-odoo` segue
  ancora la predefinita. Criteri 1 e 2 di UX-016 §18 con Playwright, 1440 e 375, chiaro e scuro, admin e P2.
- **Dopo la revisione di `3f09014`.**
  - Le persone di un workspace non leggono mai nome, cartella o host di una destinazione della macchina: il job la
    chiama «a destination of the server» (`destinations.said_to`, titolo, righe ed errori di copia, rotazione e
    «Riporta qui», che finiscono anche nel registro del workspace), e `CustomerView` toglie dal job letto da loro i
    `places` delle destinazioni della macchina (anche le righe di rclone o di un rilascio di prima).
  - La migrazione non porta le scelte di un test, di una staging o di un'istanza che non c'è. Una scelta rimasta
    (di un test, di una staging, di un server tolto) non blocca Elimina né l'uscita di un workspace
    (`offsite_chosen`), e `""` la toglie sempre. Rinominare o togliere un server sposta o toglie le sue scelte; un
    server nuovo non eredita quella di uno di prima con lo stesso nome.
  - `offsite_adopt` adotta solo una destinazione del workspace arrivata nella stessa richiesta (spostamento,
    consegna), mai una della macchina che riceve.
  - Un centrale di questo rilascio che disegna la scheda Backup di una macchina del rilascio di prima (senza
    `offsite`) mostra il suo «Copia anche in» e lo salva con i backup automatici, sempre con la destinazione di
    adesso. Il «da nessuna parte» di quel modulo, per chi non vede la predefinita, non cambia niente fino alla fetta 8.
  - `tests/test_offsite_review.py` (7 test, rossi su `3f09014`).
- **Resta per le fette dopo.** La coda e gli altri tipi di backup (fetta 2), gli avvisi «da guardare» e la
  campanella, `places`.

## Com'è nel codice (fetta 2)

Fetta 2, «La coda», sul ramo `ad016-s2-queue` da `eecc098`.

- **Il modulo.** `offsite.py`, `OffsiteQueue`: `pending` (cosa c'è da copiare), `start` (il job), `end` (l'osservatore
  della fine dei job, come `deploys.Recorder`), `scan` (il giro: all'avvio dopo 30 s e ogni 10 minuti), `copy`,
  `rotate`. Il job «Off-site copy of <file> to <destinazione>» (per una persona di workspace: «to a destination of
  the server») porta l'istanza in `instances`, per chi lo vede, e tiene `offsite.LOCK` (`JobManager.submit(locks=)`):
  il lock dell'istanza resta libero, `running_on` non lo conta, gli osservatori (deploy, log dell'istanza) non lo
  guardano.
- **Chi entra.** Un file della cartella dei backup di una produzione con la ricevuta «here» (`backupcheck.record` la
  scrive ora), nato (mtime) non prima del `since` della destinazione effettiva (`Effective.since`), non già copiato
  lì, non in coda. Una copia fallita torna dopo `RETRY_AFTER` (30 minuti), al più `TRIES` (3) volte; poi il backup
  dopo. Una copia interrotta (OmniaCLI fermato) ha `tried` e niente esito: il giro la riprende.
- **La ricevuta** in `.omniacli-backups.json`: `offsite: {<destinazione>: {tried, copied, error, tries, job}}`. La
  serie di copie fallite di una destinazione sta a parte, `.omniacli-offsite.json` (600) nella stessa cartella:
  la rotazione locale toglie un backup e la sua ricevuta, non la serie.
- **Avvisi.** Il job che ha fatto il backup ha «Off-site copy: job <id>», o l'avviso «No off-site copy: …» e finisce
  «con avvisi». La mappa e la campanella hanno `offsite_none` (una produzione con almeno un backup fatto qui e senza
  destinazione, `warning`) e `offsite_failed` (la serie, `critical`, chiave sul momento della prima copia fallita).
  Non diventano cose da guardare un job di copia, né un backup il cui solo avviso è la destinazione mancante; un
  automatico fallito per la sua copia non è anche «The automatic backup … failed».
- **La pianificazione.** `Scheduler.run` non copia più. `ScheduleHistory.copied` lega la riga al job della copia,
  `runs` le dà il peggiore dei due (`offsite: true` quando è la copia). «Se fallisce, avvisa» parte alla prima copia
  fallita di una serie di un automatico, non a ogni notte.
- **Rotazione fuori sede** dopo la copia: quella di prima della fetta, `scheduled_` con la rotazione dell'istanza nella
  destinazione di adesso; a mano e archivi mai (risposta 2 di Carlo). Gli ultimi 3 `pre-update_` e le destinazioni di
  prima aspettano i fatti (fetta 3, vincolo 4); un errore è un avviso del job.
- **Prova.** `tests/test_offsite_queue.py` (11 test, il file non si carica su `eecc098`), più
  `test_destinations.py::test_the_automatic_backups_copied_out_and_told` e
  `test_offsite_review.py::test_a_workspaces_people_never_read_the_machines_destination`, rossi su `eecc098`.
- **Il lab (30/11/2026).** lab5 non è nato: il PC non ha più istanze inotify per root (128, prese da lab1-4 e dagli
  altri container) e systemd del container esce con «Too many open files»; alzare `fs.inotify.max_user_instances` è
  una modifica dell'host, da fare a mano. Al suo posto: il pannello del worktree su 127.0.0.1:8097 con un workspace
  `acme` (produzione `acme-odoo`, staging `acme-stg`), Odoo finto (click-odoo che scrive 2,5 GB a caso, o 200 MB),
  rclone vero e un SFTP vero usa e getta (`lab5-sftp`, 172.30.0.25).
  - Aggiornamento con backup prima: 14,0 s senza destinazione; 15,3 s con la destinazione (la copia parte alla sua
    fine: +9,5%). Un secondo aggiornamento partito 2 s dopo l'inizio della copia del primo è finito mentre la copia
    girava (nessuna attesa di lock), ma in 49 s: il suo backup da 2,5 GB ha impiegato 40 s invece di 6, sullo stesso
    disco della cifratura dell'altro. Pull, update e riavvio uguali (8 s). Il +10% vale per il lock, non per il disco
    condiviso: da decidere se la copia gira con `nice`/`ionice`.
  - Destinazione ferma (`docker stop`): due backup automatici riusciti, due copie fallite, 1 voce `offsite_failed`
    con la stessa chiave, «Se fallisce, avvisa» tentato una volta (senza SMTP: «not notified»), la riga della
    pianificazione «failed» con `offsite`. Destinazione di nuovo su: la copia dopo riesce e la voce sparisce.
  - Rotazione: dopo 4 aggiornamenti 3 copie `pre-update_`; degli automatici la rotazione dell'istanza (2/1/1: 1);
    i 2 a mano restano.
  - Persona del workspace (mario): 0 volte `sftp-lab5`, `vault/omnia`, `172.30.0.25` in mappa, campanella e job.
- **Dopo la revisione di `5693997`.**
  - La serie tiene `told`: «Se fallisce, avvisa» parte alla prima copia automatica fallita di una serie, anche se la
    serie l'ha aperta un backup a mano, prima di un aggiornamento o un archivio; una volta per serie.
  - Una copia fermata a mano ha nella ricevuta l'errore «stopped by …», un tentativo e `stopped`: il giro non la
    riprende; non apre una serie. Un backup sparito prima del suo turno (la rotazione qui) non è un errore: il job lo
    dice e finisce, senza ricevuta né serie.
  - Il job che ha fatto il backup nomina la copia anche quando l'ha avviata il giro mentre lui girava ancora (verifica,
    Git pull, script) o quando è già finita: dalla coda o dal `job` della ricevuta. La riga della pianificazione segue
    la copia rifatta (`ScheduleHistory.recopied`); una copia interrotta da un riavvio non è un esito.
  - Rotazione: solo `scheduled_` nella destinazione di adesso, come prima della fetta (sopra).
  - Una destinazione sparita non dice il suo nome a un'istanza di un workspace; «Off-site copy failed» e l'oggetto
    della mail in italiano; i backup la cui copia è stata fermata o ha esaurito i tentativi sono una voce
    `offsite_given_up` («N backup non sono fuori sede»).
  - La copia gira a priorità minima: rclone con `nice -n 19 ionice -c3`, la cifratura in un thread suo con nice 19 e
    classe I/O idle (mai un thread del pool). Sul sostituto del lab non cambia la misura: lo scheduler dell'NVMe è
    `none` (ionice non ha effetto) e il rallentamento viene dalla scrittura in cache di 2,5 GB per parte su un PC con
    3 GB liberi. Rimisurato il 30/11 con la priorità minima (backup da 2,5 GB): senza nessuna copia 4 aggiornamenti
    in 14,4, 30,8, 16,4 e 21,7 s; con la copia di un altro backup in corso 49,6 e 36,6 s (il secondo finito mentre la
    copia girava ancora). Pull, update e riavvio sempre 8 s; la differenza è tutta nel backup dell'aggiornamento.
  - `tests/test_offsite_queue_review.py` (11 test, rossi su `5693997`).
- **Resta per la fetta 3.** La rotazione cancella ancora per nome, senza i fatti (vincolo 4): due macchine con lo
  stesso server sulla stessa cartella si ruotano a vicenda, come prima di questa fetta. I caricati (fetta 7), la
  riga del dialogo «Backup adesso», `places`.

## Com'è nel codice (fetta 3)

Fetta 3, «Fatti e colonna Dove», sul ramo `ad016-s3-facts` da `0cd8390` (fetta 2 non ancora in `carlo_dev_2026`).

- **L'id della macchina.** `offsitefacts.identity`: `/var/lib/omniacli/machine-id.json` (600), `{id, facts_since}`,
  fatto alla prima partenza di questo codice (prima di ogni copia). Nel purge (`postrm`). Mai in chiaro nella
  destinazione.
- **I fatti.** Dopo la copia e prima della ricevuta «copied», `<copia>.ocpf.facts`, cifrati con la chiave della
  destinazione in un contesto loro (`remote backup facts`: un file di fatti non si apre come copia né il contrario).
  Contengono id della macchina, server, ruolo, workspace, tipo, momento del backup, SHA-256, dimensione e quello che
  `dumpinfo.read` legge (versione, database, moduli, allegati), calcolati nel thread a priorità minima. Se i fatti non
  si scrivono la copia è fallita (serie, ricevuta) come ogni altro errore. `offsite.copies_in`: una copia è presente
  con i suoi fatti, o senza se nata (data nel nome) prima di `facts_since`; senza fatti e dopo è un caricamento
  interrotto.
- **La rotazione** (`OffsiteQueue.rotate`, `rotate_in`). Per tipo: automatici (dall'01/12/2026 anche gli archivi `scheduled_archive_`)
  con la rotazione dell'istanza, gli ultimi 3 `pre-update_`; a mano e archivi fatti a mano mai. Nella destinazione di adesso e in
  quelle di prima che le ricevute dei backup ancora qui nominano (`copied`), se esistono e l'istanza le può usare. Il
  conto dei tenuti si fa fra le copie non note come di un'altra macchina; i fatti si leggono delle copie che
  cancellerebbe e di quelle che terrebbe al loro posto se le ricevute non dicono che sono sue (una volta, poi
  `owners` in memoria). Si cancella solo quando nessuna è di un'altra macchina; se ce n'è, si tolgono dal conto e si
  riconta. Fatti che non si aprono con la chiave (`offsitefacts.Unreadable`): di un'altra macchina. Una copia di
  questa macchina senza fatti, con la ricevuta esaurita o fermata, si cancella.
- **L'elenco.** `offsite.Listings`: un `rclone lsjson -R` per destinazione, tutta (`--contimeout=5s`), in memoria
  `TTL` 600 s, riletto in background; una richiesta aspetta al più `WAIT` 5 s. Una copia, i suoi fatti o una
  cancellazione aggiornano l'elenco in memoria senza rileggerlo. Le destinazioni lette: l'effettiva di ogni istanza e
  quelle nominate dalle ricevute (`OffsiteQueue.used`).
- **`places`.** `/api/backups` (pagina Backup), `/api/servers/<s>/<r>/backups?offsite=1` (scheda Backup),
  `GET /api/v1/instances/<s>/<r>/backups` e MCP `list_backups`: `{machine: {present}, offsite: [{destination, label,
  workspace, state, copied, job}], pending}`, stati `present`, `copying` (job in coda o in corso), `unknown` (elenco
  non ancora letto e la ricevuta dice copiata). In testa a `/api/backups`: `destinations` (stato dell'elenco:
  `ready`, `reading`, `slow` oltre `WAIT`, `error`) e `places_pending`; la pagina chiede subito senza aspettare e
  poi, se serve, con `wait=1`. Per le persone di un workspace le destinazioni della macchina hanno nome, tipo ed
  errore vuoti.
- **Le righe solo fuori sede** (`here: false`): Scarica e Ripristina spenti con il motivo, «Riporta qui»
  (`remote-backups/fetch` con il nome del backup, e la destinazione se data): `OffsiteQueue.fetch` legge prima i
  fatti (una copia di un'altra macchina non si porta), controlla lo SHA-256, rimette il momento del backup e scrive la
  ricevuta con la copia già fatta (la coda non la rifà). Nel registro «bring back an off-site copy». Le copie note
  come di un'altra macchina non sono righe.
- **Elimina con la casella** (`omniaAskCheck` in `base.html`): `offsite: true` in `backups/delete`, solo admin della
  macchina (`machine_admin`); prima le copie (solo di questa macchina o di prima dei fatti, altrimenti rifiuto e il
  file qui resta), poi il file. Nel registro «delete off-site copy» per destinazione. La riga solo fuori sede vuole la
  casella spuntata.
- **Pagina e scheda.** Colonna Dove (`.bk-place` in `base.html`), filtro «N produzioni con l'ultimo backup solo sulla
  macchina» (`#only-here`: l'ultimo backup di ogni produzione non staging senza posto fuori sede, solo quando gli
  elenchi sono letti), una riga per destinazione che non risponde. Nella scheda Backup «Copie in…» resta solo per una
  macchina del rilascio di prima.
- **Prova.** `tests/test_offsite_facts.py` (7 test; il file non si carica su `0cd8390`). Cambiati con la fetta:
  `test_offsite_queue.py::test_the_rotation_there_by_kind` (gli ultimi 3 `pre-update_`),
  `test_offsite_queue_review.py::test_the_rotation_off_site_in_the_destinations_of_before`, e i conteggi dei file
  della destinazione (ora con i fatti) in `test_offsite_queue.py`, `test_destinations.py`, `test_offsite_review.py`.
- **Il lab (30/11/2026).** lab4 col codice del ramo e un pannello sostituto B dal worktree su 127.0.0.1:8097, tutti e
  due con un server `acme-mach` e la stessa `sftp-a` (stessa cartella, stessa chiave, un SFTP usa e getta), rotazione
  1 giorno: 6 giri alternati, **0 copie dell'altra cancellate** in ognuno, ognuna tiene la sua ultima e lascia quella
  dell'altra («a copy of another machine, left»). Criteri di UX-016 §18 con Playwright come admin della macchina e
  come admin del workspace `acme`, 1440×900 e 390×844: 6 (`tr[data-file]` 33 righe, 33 file distinti), 10 (casella
  «anche la copia in sftp-a» non spuntata, la riga resta con la sola pastiglia `sftp-a ✓`, «Riporta qui» la rimette
  con le due), 11 (0 «lab4», «sftp-a», «sftp://», «/var/», «/srv/», IP nel DOM e nel JSON della pagina Backup e
  delle schede; «sftp-ws» sì; nessuna casella in Elimina), 13 (500 backup in più, pannello riavviato, `sftp-ws`
  fermo: prime righe in 0,18 s, riga «sftp-ws non risponde» a 5,5 s, le altre righe ci sono). `scrollWidth` 390 al
  telefono.
- **Dopo la revisione di `26437e6`.**
  - Elimina con la casella è un job («Delete <file> of <istanza> and its copies off site»): prima legge di chi è ogni
    copia in ogni destinazione, e se una non è di questa macchina non cancella niente (nemmeno il file qui); poi
    cancella copia per copia, e ogni cancellazione va nel registro appena fatta; i fatti dopo la copia (se non si
    cancellano è un avviso: fatti senza copia non sono una copia). La pagina va al job.
  - Di chi è ogni copia (`offsite-owners.json` accanto all'id, 600, nel purge): dopo ogni elenco, nello stesso task in
    background, si leggono una volta i fatti delle copie delle cartelle delle istanze di questa macchina che le sue
    ricevute non nominano; i proprietari delle copie sparite si dimenticano. Finché non si sa, la copia è «…» e mai una
    riga «solo fuori sede»; una di un'altra macchina non è mai una riga.
  - Una destinazione che risponde con un errore è come un elenco non letto: pastiglia «…» dalle ricevute, fuori dal
    filtro «solo sulla macchina».
  - L'id della macchina non si riscrive mai: un file che c'è e non si legge (o non ha un id di 32 caratteri esadecimali)
    ferma copie, rotazione e cancellazioni fuori sede col motivo, finché qualcuno non lo ripara o lo sposta.
  - I fatti sono legati alla loro copia: `file` + `.ocpf` è il nome della copia e `server`/`role` la sua cartella;
    altrimenti non sono i suoi fatti (mai di questa macchina, mai riportata qui).
  - Gli archivi automatici: una costante sola, `offsite.ROTATE_AUTOMATIC_ARCHIVES`. Era `False` (come i backup a mano)
    in attesa della decisione di Carlo; dall'01/12/2026 è `True` (sua risposta, sopra): fuori sede ruotano con gli altri
    automatici, nello stesso conto della rotazione dell'istanza; gli archivi e i backup fatti a mano mai
    (`test_offsite_facts_review.py::test_the_automatic_archives_are_one_constant`).
  - **Una macchina clonata** (un'immagine della VM, un ripristino del disco su un'altra macchina) porta con sé
    `machine-id.json`: due macchine con lo stesso id e un server con lo stesso nome nella stessa cartella si ruotano a
    vicenda le copie, come prima di questa fetta. Rimedio: sulla copia si sposta `machine-id.json` prima del primo
    avvio (ne nasce uno nuovo; le copie fatte prima restano dell'originale). Il contrario, **riprendere le copie di un
    id di prima** (una macchina reinstallata, il purge ha tolto l'id): si scrive a mano, come root, l'id di prima nella
    lista `also` di `machine-id.json` e si riavvia OmniaCLI; da lì quelle copie sono di questa macchina (righe,
    rotazione, Elimina, Riporta qui). L'id di prima si legge nei fatti di una copia (`offsitefacts.read` con la chiave
    della destinazione). Una pagina o un'azione REST/MCP per farlo («Prendi le copie di un'altra macchina…», con l'elenco
    degli id trovati nei fatti e quante copie ha ognuno, solo admin della macchina, nel registro) è lavoro di circa
    0,5 g: non è in questa fetta.
- **Resta per le fette dopo.** Il centrale e le macchine ferme (fette 4-6), i caricati in `_uploads/` (fetta 7), la
  prova della prima domenica (fetta 8). Una destinazione che smette di rispondere si vede al prossimo rinnovo
  dell'elenco (≤ 10 minuti). Le copie fatte dal rilascio di prima dopo `facts_since` (un ritorno indietro) non hanno
  fatti: non sono presenti e la rotazione non le tocca.

## Com'è nel codice (fetta 4)

Fetta 4, «Il centrale conosce le destinazioni», sul ramo `ad016-s4-central` da `e80e3ab` (fette 2 e 3 non ancora in
`carlo_dev_2026`).

- **Il modulo.** `offsitecentral.py`: l'istantanea e la revisione (lato macchina), il controllo dell'istantanea, la
  fusione con le chiavi superate, quello che se ne dice e i file (lato centrale).
- **L'export.** `GET /api/offsite/v1/snapshot` sulla macchina (`offsitecentral.API`): id della macchina, destinazioni
  intere (impostazioni, segreti, chiave), predefinita, scelte, inventario delle istanze (server, ruolo, workspace,
  produzione, staging, versione di Odoo); nessuna copia. Risponde solo al collegamento con ruolo admin dopo
  `X-OmniaCLI-Role-Cap` (`offsite_link_only`), `Cache-Control: no-store`, ogni lettura nel registro con `on_behalf`
  (`identity_read`, ora con il suo `check`). Il proxy `/links/<m>/` rifiuta `api/offsite` con 404 come `api/identity` e
  `api/pages` (anche `..` e `%6F`). Nessun gemello REST/MCP.
- **`offsite_revision`** in `/api/info`, detto solo a un collegamento con ruolo admin: SHA-256 di predefinita, scelte, destinazioni e
  istanze (senza la versione di Odoo). Un segreto ci entra solo come HMAC con chiave la chiave stessa della
  destinazione (256 bit casuali), la chiave solo con la sua impronta: cambia con una password o una chiave cambiata e
  non dice nessuna delle due. Ricalcolato quando cambia il file o l'elenco delle istanze. **Scelta mia**: le istanze
  nella revisione (l'ADR diceva predefinita, scelte e destinazioni), così un'istanza nuova arriva al centrale col
  giro dopo.
- **Il centrale.** `machine-destinations/<link>.json` in `/var/lib/omniacli` (600, cartella 700): **il file è
  l'interruttore**; spento, si cancella. Sul centrale si rilegge (`offsite_refresh`): ogni 10 minuti (`offsite_loop`,
  ogni `OFFSITE_TICK` 60 s guarda chi ha più di `READ_EVERY`) se `offsite_revision` è cambiata; subito, prima della
  risposta, dopo una scrittura riuscita attraverso il collegamento (`OFFSITE_WRITES`: salva, elimina, predefinita,
  destinazione di un'istanza, pianificazione del backup; pagine, REST della macchina, e `call_linked` con
  `set_default_destination`/`set_instance_destination`). Una lettura fallita lascia la copia com'era e dice il motivo
  (`read.error`, nel registro come `failed`); un'istantanea fuori forma (`offsitecentral.checked`) si rifiuta intera.
  Una lettura che finisce dopo lo spegnimento non riscrive il file. Un collegamento eliminato cancella la copia, uno
  rinominato la sposta.
- **Le chiavi che cambiano** (`merge`): ogni (destinazione, chiave) con impronta, prima e ultima volta vista. Una chiave
  superata di una destinazione della macchina (rifatta, o tolta) resta finché una copia nel suo posto può servirle
  (§16.4.4, `still_needed`); una destinazione di un workspace uscita dall'istantanea si cancella subito con tutte le
  sue chiavi. `keys_for` dà le
  chiavi da provare per una copia (quella di adesso, poi le superate dello stesso posto, la più nuova prima): è per le
  fette 5-6.
- **L'interruttore.** Pagina Collegamenti, «Tieni qui le destinazioni…» / «Non tenere più le destinazioni…» con il
  nome scritto (`omniaTypeName`), la riga «Destinazioni tenute qui: N · Chiavi superate: N · lette il …» o il motivo;
  `GET|POST /api/link-destinations/{name}`; REST `GET|POST /api/v1/links/{name}/destinations` (`confirm`, `on`); MCP
  `link_destinations_status`, `keep_link_destinations`. Admin del centrale o suo token admin, mai un CI, un
  workspace, un collegamento (`kept_act`, `kept_refusal`). Nel registro: acceso, spento, ogni lettura con le
  destinazioni aggiunte, superate, revocate, scadute (solo nomi). Il modello della pagina Collegamenti prende
  `offsite` (conteggi e momenti, nessun segreto), un'aggiunta in `agent_api` 4; il pulsante si disegna solo senza
  prefisso (mai sulla pagina di un'altra macchina disegnata qui).
- **Backup cifrato e purge.** Slot `machine_destinations` (cartella) in `centralbackup.INVENTORY`, ripristinato 600 in
  una cartella 700; `postrm` toglie `/var/lib/omniacli/machine-destinations`.
- **Prova.** `tests/test_offsite_central.py` (11 test; il file non si carica su `e80e3ab`).
- **Il lab (30/11/2026).** lab3 centrale e lab4 macchina col codice del ramo, due SFTP usa e getta (`s4-sftp-a`,
  `s4-sftp-ws`), Playwright come admin di lab3 (schermate in `scratchpad/ad016s4/`):
  - acceso con il nome alle 18:30:31: file 600 in cartella 700, la password di `sftp-a` dentro (1 volta), nel
    registro di lab4 `GET /api/offsite/v1/snapshot -> 200 for admin`;
  - `sftp-b` creata su lab4 direttamente alle 18:30:50, sul centrale alle 18:40:45 (9 min 55 s, «its revision, every
    10 minutes», `for offsite-round` nel registro di lab4);
  - attraverso il collegamento (la pagina Destinazioni di lab4 disegnata da lab3): `sftp-ws` di `acme` eliminata,
    tolta dalla copia subito (revocata, nessuna chiave tenuta); `sftp-b` eliminata e rifatta con un'altra chiave:
    la nuova corrente e la vecchia superata fino al 31/12/2027; ogni risposta in 0,10-0,11 s con la copia già
    aggiornata;
  - `/links/lab4/api/offsite/v1/snapshot`, con `..` e con `%6F`: 404;
  - backup cifrato del centrale (verso `s4-sftp-a`): lo slot c'è (`lab4.json`), la password non si legge nel `.occb`,
    il ripristino in una cartella nuova rimette il file identico byte per byte, 600 in 700;
  - spento con il nome: il file sparisce, nel registro «no more kept»;
  - per valore (3 password e le chiavi delle destinazioni, correnti e superate): 0 in registri, job, cronologia delle
    pianificazioni e journal di lab3 e lab4, e nelle pagine e risposte lette dal browser.
- **Dopo la revisione di `1d743e5`.**
  - **Mai sotto un'altra macchina.** Salvare un collegamento con un altro indirizzo o host SSH (`another_machine`)
    cancella la copia, nel registro; un'istantanea con un id di macchina diverso da quello della copia non si prende
    («answers as another machine»: spegnere e riaccendere se è quella da tenere); all'avvio i file di collegamenti
    che non ci sono più (`links.yaml` cambiato a mano) si cancellano.
  - **Il backup del centrale non riporta niente indietro.** Spegnimenti e revoche (nome, workspace, impronta) vanno
    in `machine-destinations-off.json` accanto alla cartella, 600, con il loro momento (lo spegnimento al
    microsecondo contro il `stamp` dell'accensione), in uno slot suo del backup e nel purge, ricordati 400 giorni (più
    del backup più vecchio, 12 mensili). Un ripristino fonde il registro della macchina e quello del backup e lo
    applica ai file che rimette: un collegamento spento dopo la sua accensione non torna, una destinazione revocata
    sparisce dalla copia. Un backup fatto dopo una riaccensione la riporta.
  - **Le chiavi superate** restano finché servono (§16.4.4 riscritto sopra): `places` nell'istantanea,
    `still_needed`, e nello stato `oldest_there` al posto di `until`.
  - **Un'istantanea di qualunque forma** è una `SnapshotError` col motivo (ogni eccezione del controllo), il corpo si
    legge in un thread e un JSON annidato troppo è «did not answer JSON»: mai un 500, e il motivo va sempre in
    `read.error`.
  - **Una regola per il nome.** Il nome di un collegamento con la copia è quello di `config.SERVER_NAME` fino a 200
    caratteri (`LINK_MOST`, il file resta sotto i 255 byte): oltre, l'interruttore risponde 400, e rinominare in un
    nome così un collegamento con la copia si rifiuta. Spento, si toglie anche un `.tmp` rimasto.
  - `tests/test_offsite_central_review.py` (10 test, rossi su `1d743e5`), più
    `test_offsite_central.py::test_the_keys_that_change_and_the_workspaces_taken_away` cambiato con la regola.
- **Resta per le fette dopo.** Le righe del centrale dalle destinazioni di una macchina ferma e «Scarica» (fetta 5),
  il ripristino altrove con le credenziali nel corpo (fetta 6): leggono `Store.load` e `keys_for`, e il loro uso va
  nel registro con `on_behalf` (vincolo 6). Il trattamento dei dati prima di accendere l'interruttore su macchine di
  clienti resta da verificare («Non verificato»).

## Com'è nel codice (fetta 5)

Fetta 5, «Una macchina ferma», sul ramo `ad016-s5-stopped` da `19f0749` (fette 2-4 non ancora in `carlo_dev_2026`).

- **Il modulo.** `offsitestopped.py`: l'elenco delle destinazioni tenute (`list_kept`), le righe (`said_rows`), i fatti
  di una copia con la chiave che li apre (`facts_of`), la lettura (`cat`, `rclone cat`) e la decifratura mentre arriva
  (`decrypted`). In `pullcrypto` la decifratura in flusso sullo stesso formato (`StreamDecryptor`, `decrypt_bytes`):
  un blocco esce solo dopo che si è aperto, e l'ultimo solo con il segno di ultimo.
- **Le righe.** `/api/backups?link=<m>` per un admin del centrale (`kept_refusal`, `listed_links`), con l'interruttore
  acceso e la macchina che non risponde (non «più vecchia»): il centrale elenca le destinazioni dell'istantanea
  (`Store.load`), una volta ciascuna, in parallelo, 5 s ciascuna (`LIST_WAIT`), senza tenere niente; prende le
  cartelle `<server>/<role>` dell'inventario e le copie con i fatti (`offsite.copies_in(names, "")`: il centrale non
  sa `facts_since`, quindi le copie del rilascio di prima non sono righe). Una riga per backup, le pastiglie di ogni
  destinazione che lo tiene, `places.machine.present` `null` («Macchina ?»), `download` del centrale, niente Elimina.
  L'elenco parte accanto alla lista della macchina dopo `STOPPED_AFTER` (2 s) senza risposta, e si annulla se lei
  risponde: una macchina che non risponde affatto (5 s, `LIST_TIMEOUT`) ha le righe entro 7 s.
- **La pagina.** La riga «<m> non risponde (<motivo>): qui ci sono le sue N copie fuori sede, lette da …», con il
  `title` «… Finché non risponde, nessuno ruota le sue copie»; una riga per destinazione che non risponde.
  «Ripristina in un'istanza nuova…» c'è, spento, con il motivo (fetta 6). Con l'interruttore spento la riga della
  macchina dice in più dove accenderlo (`not_kept`).
- **Scarica.** `GET /offsite-copies/<link>/<destinazione>/<server>/<ruolo>/<file>`, solo admin del centrale. Prima
  `probe_link`: se la macchina risponde, 409 (il file si scarica dalla sua riga). Poi i fatti, in memoria (mai su
  disco), con le chiavi di `keys_for` (la chiave che apre i fatti è quella della copia), legati alla copia (`bound`) e
  con l'id della macchina dell'istantanea; altrimenti 409 col motivo. Il primo pezzo si legge prima della risposta (una
  copia che non si legge affatto è un errore detto, 502). La risposta porta `Content-Length` = la dimensione dei
  fatti: è lei che fa di una risposta finita prima un download fallito (senza, il middleware chiuderebbe pulito una
  risposta a pezzi e il browser terrebbe un file più corto). L'ultimo blocco esce solo se SHA-256 e dimensione del
  tutto sono quelli dei fatti.
- **Registro.** Ogni elenco («the copies off site of <m> listed in … with the credentials kept here: <m> does not
  answer»), l'inizio di uno scarico, la fine intera o interrotta, con `on_behalf` e `server` = il collegamento.
- **REST e MCP.** `GET /api/v1/links/{name}/copies`, `link_offsite_copies`: le stesse righe; `answers: true` senza
  righe quando la macchina risponde. Lo scarico è una route della pagina, senza gemello (byte, non dati).
- **Prova.** `tests/test_offsite_stopped.py` (9 test; il file non si carica su `19f0749`).
- **I sostituti (30/11/2026).** lab3, lab4 e lab5 non usati. Due pannelli dal worktree: la macchina `m5` su
  127.0.0.1:8098 (workspace `acme`, produzione `acme-odoo`, Odoo finto da 24 MB) e il centrale su 127.0.0.1:8099,
  collegati con ruolo admin; un SFTP usa e getta (`s5-sftp`, 127.0.0.1:2232); rclone 1.60 vero; Playwright come admin
  del centrale. Due backup a mano copiati in `sftp-a` con i fatti, interruttore acceso, poi il pannello della
  macchina ucciso (`SIGKILL`):
  - righe in 0,22 s dall'uccisione: «m5 non risponde (connessione non riuscita…): qui ci sono le sue 2 copie fuori
    sede, lette da sftp-a.», 2 righe «Macchina ? · sftp-a ✓», menu «Scarica» e «Ripristina…» (spento), 0 «Elimina…»;
    `scrollWidth` 390 al telefono;
  - Scarica dal browser: 25.165.824 byte in 1,0 s, SHA-256 uguale ai fatti e al file sulla macchina; 0 file nuovi nella
    cartella del centrale e in `/tmp` (`omniacli-*`);
  - la copia dell'altro backup accorciata a mano di 5.000 byte: il browser ha il download fallito; `curl` esce con 18
    («transfer closed with 1048576 bytes remaining»: l'ultimo blocco trattenuto); la copia intera con `curl` 0;
  - nel registro del centrale gli elenchi, l'inizio e la fine (intera, e «ended before its end» con 502) con
    `on_behalf: admin`;
  - per valore (password dell'SFTP, chiave della destinazione, token del collegamento): 0 nei registri e nei job delle
    due macchine, nei log dei pannelli, nelle pagine e nelle risposte lette dal browser.
  - Un download interrotto lascia nel journal del centrale un traceback di uvicorn («Too little data for declared
    Content-Length»): è la chiusura voluta, non un difetto.
- **Resta per la fetta 6.** Il piano dai fatti e il ripristino altrove: `facts_of` dà già la destinazione con la chiave
  che apre la copia e i fatti controllati; il corpo della richiesta alla macchina che riceve li porta (vincolo 6), e il
  suo uso va nel registro come qui.

## Com'è nel codice (fetta 6)

Fetta 6, «Il ripristino altrove», sul ramo `ad016-s6-restore` da `b0922e3` (fette 2-5 non ancora in
`carlo_dev_2026`). Prima, la revisione della fetta 5 (commit suo, `tests/test_offsite_stopped_review.py`, 4 test rossi
su `b0922e3`):
- una copia più grande sotto il nome di un backup non arriva mai alla dimensione detta prima del controllo dello
  SHA-256 (i pezzi prima dell'ultimo sono sempre meno della dimensione dei fatti: un ultimo pezzo di una copia intera
  non è mai vuoto, `pullcrypto.encrypt_file`);
- la lista decide «ferma» con `/api/info`, come lo scarico e REST (`probe_link` accanto all'elenco, `STOPPED_PROBE`
  3 s): una macchina la cui lista fallisce ma che risponde non ha righe «Macchina ?»;
- un token limitato ad alcuni server non arriva alle copie né alle destinazioni tenute (`kept_refusal`);
- quello che rclone dice di una copia nomina la destinazione, mai host, cartella o impostazioni
  (`offsitestopped.hidden`, anche per l'errore di `rclone obscure`).

- **Il modulo.** `offsiterestore.py`: la route interna (`API` = `/api/offsite/v1/restore`), i fatti che la macchina
  prende (`checked_facts`), il piano dai fatti (`info_of`, la forma di `dumpinfo.read`), la destinazione nel corpo
  (`carried`, `taken`), la cartella del job (`FOLDER_PREFIX`) e il motivo di un riavvio (`IF_INTERRUPTED`). I fatti
  di una copia dicono in più `unpacked`, `dump` ed `extensions` (`offsitefacts.of_backup`): lo spazio e pgvector del
  piano; una copia di prima li ha senza, e lo spazio si stima dalla sua dimensione.
- **Sul centrale** (`offsite_restore_act`, solo i suoi admin, `kept_refusal`). `GET /api/offsite-restore`: i fatti
  aperti con `offsitestopped.facts_of` (la chiave di adesso o una superata), mandati a ogni altro collegamento in
  parallelo (`PLAN_WAIT` 3 s ciascuno) o a quello scelto; ogni macchina con il suo motivo (nessun template di quella
  versione di Odoo, nessun workspace che la tiene, OmniaCLI più vecchio: 404, collegamento non admin: 403, «non
  risponde»); scelta la prima che la tiene. `POST /api/offsite-restore`: la stessa richiesta senza prova a vuoto, con
  la destinazione intera nel corpo (`carried`); la risposta dice il job e il suo indirizzo
  (`/links/<macchina>/jobs/<id>`). Nel registro del centrale chi l'ha chiesto, la macchina della copia, quella che
  la riceve e il job, con `on_behalf`.
- **Sulla macchina che riceve** (`offsite_restore_here`): solo il collegamento admin del centrale
  (`offsite_link_only`), 404 dal proxy (`api/offsite`). Il piano è `restore_new` con `offsite` (i fatti al posto del
  dump: niente nell'area di import, lo spazio conta anche la copia cifrata). La creazione: la destinazione presa dal
  corpo e controllata come `destinations.yaml` (`parse_destination`), tenuta solo nella chiusura del job e tolta
  appena la copia è qui. Il primo passo, «--- Bring the backup from <destinazione>» («Porta il backup da …»), è
  `destinations.fetch` in `.offsite-<job>` dell'area di import del workspace (700), poi SHA-256 e dimensione contro
  i fatti, poi `dump_info` del file vero (la versione deve essere quella dei fatti) e i passi di oggi; la cartella
  se ne va alla fine, qualunque fine; una copia che non va il nome riservato nel workspace torna libero
  (`rename_in_workspaces`). Nel registro della macchina il collegamento, `on_behalf`, la destinazione e il file.
- **Il riavvio.** Il job scrive `if_interrupted` nel suo risultato (`JobManager.save`): al riavvio `_load` lo
  chiude «failed» con «OmniaCLI on this machine restarted before the end: the credentials of the destination were
  in this job's memory only and are gone. Try again from the central panel» («… Riprova dal centrale»). La pulizia
  dell'area di import toglie le cartelle `.offsite-*` dei job finiti.
- **La pagina.** Nel dialogo «Ripristina in un'istanza nuova…» il campo **Server** (UX-016 §8), solo sul centrale
  per i suoi admin (`restore_links`: i collegamenti con le destinazioni tenute, almeno due collegamenti), per le
  righe di una macchina collegata: la macchina del backup per prima («non risponde» se è ferma), poi le altre, chieste
  e spente col loro motivo; un backup solo sulla macchina, o di una macchina le cui destinazioni non sono tenute qui,
  ha le altre spente col motivo. Su un'altra macchina la staging è spenta («La produzione è su lab3, che non
  risponde: fanne un'istanza nuova su un altro server.» o «solo sul server della sua produzione»), il piano dice
  da dove arriva il file. Le righe di una macchina ferma hanno «Ripristina…» acceso.
- **REST e MCP.** `POST /api/v1/links/{name}/copies/restore`, `restore_offsite_copy` (`dry_run` vero: le
  macchine e il piano; falso con `target`: il job).
- **Riporta qui** (§16.6 punto 5) era già della fetta 3: `remote_backup_fetch` legge la destinazione dall'elenco e
  dalle ricevute, non dalla pianificazione.
- **Prova.** `tests/test_offsite_restore.py` (9 test; il file non si carica su `b0922e3`).
- **Dopo la revisione di `1c2e961`** (7 test in più nello stesso file, rossi su `1c2e961`):
  - il job della macchina che riceve non nomina mai dove sta la destinazione: la copia arriva con
    `offsiterestore.bring` (rclone senza il job, quindi né la sua riga di comando né la sua uscita nel log), il log dice
    solo «Porta il backup da <nome>» e la dimensione; un errore passa da `offsitestopped.hidden`, che ora toglie anche
    una cartella senza «/» e ogni impostazione (utente, id della chiave S3), e prima il nome intero del remoto;
  - una creazione senza macchina si rifiuta prima di leggere i fatti con le credenziali tenute;
  - l'elenco di una destinazione che non risponde passa anch'esso da `hidden`;
  - `if_interrupted` e `reserved` sono nel file del job prima che `submit` risponda: un riavvio in qualunque punto lo
    chiude «Riprova dal centrale» e libera il nome. Un riavvio dopo che l'istanza è nata **non** la cancella (il suo
    disco, il suo database): l'errore del job dice di eliminarla prima di richiedere lo stesso nome, o di sceglierne un
    altro (la più sicura delle due);
  - una macchina che risponde (anche «più vecchia») ferma l'elenco delle sue copie partito dopo 2 s, e il registro
    dice che era partito;
  - alle macchine chieste vanno solo i fatti del piano (`SENT_FACTS`): non l'id della macchina della copia né il suo
    workspace; il database resta, perché senza nome l'istanza nuova prende il suo (`new_instance_name`) e il piano lo
    mostra.
- **Il lab (30/11/2026)**, col codice del ramo su lab3 e lab4. Il centrale è il pannello del worktree su
  127.0.0.1:8197, collegato con ruolo admin a lab3 e lab4 attraverso due tunnel SSH di questo PC
  (`ServerAliveInterval` 2 s: un tunnel muore con la sua macchina). lab3 è la macchina ferma, lab4 quella che
  riceve. Un SFTP usa e getta (`s6-sftp-a`, 172.30.0.31 sulla rete `omnia-lab`) è `sftp-a`, predefinita di lab3;
  lab4 senza predefinita. Odoo 19 vero su `acme-odoo` di lab3, con 1,5 GB a caso nel filestore: backup da 1,5 GB.
  - **La coda (fetta 2) su Odoo vero**, con rclone di lab3 a 15 MB/s (`RCLONE_BWLIMIT`, una linea lenta: senza, la
    copia di 1,5 GB dura 10 s, meno di un aggiornamento). Tre aggiornamenti (un modulo installato in produzione, con
    il backup prima): senza copia in corso 35 s e 47 s (il primo, senza limite di banda, 41 s); con la copia del
    backup del primo in corso 41 s, finito mentre la copia girava ancora (103 s, finita 59 s dopo), nessuna attesa di
    lock; il backup dell'aggiornamento 35 s contro 29 e 34 s senza copia. Ogni copia è un job suo, una alla volta (la
    seconda in coda finché la prima finisce). Con `s6-sftp-a` fermo (`docker stop`): due backup automatici riusciti,
    due copie fallite, 1 voce `offsite_failed` della campanella (chiave sul momento della prima), «Se fallisce,
    avvisa» provato una volta sola (senza SMTP: «not notified»); SFTP di nuovo su, la copia dopo riesce e la voce se
    ne va in meno di 2 minuti. Su lab4 (nessuna destinazione) «Backup adesso» finisce «con avvisi»: «No off-site
    copy: acme-odoo/production has no destination and the server has no default one».
  - **Criterio 7** con `docker stop lab3`: la riga «lab3 non risponde (connessione non riuscita…): qui ci sono le sue
    4 copie fuori sede, lette da sftp-a.» in 0,12-0,26 s dall'apertura della pagina (il tunnel morto rifiuta subito);
    4 righe «Macchina ?», 0 «Elimina…»; Scarica dal browser: 1.503.251.304 byte, SHA-256 uguale al file di lab3
    letto prima di fermarla; 0 file nuovi nella cartella del centrale e in `/tmp`.
  - **Criterio 8**, con lab3 ferma: il campo Server con «lab3 · non risponde» spento e lab4 scelto; la staging spenta
    con «La produzione è su lab3, che non risponde: fanne un'istanza nuova su un altro server.»; il piano in 0,39 s
    (Odoo 19.0, 38 moduli, «Il file arriva da sftp-a nel job: 1,4 GB…», spazio 7 GB), 0 file nell'area di import di
    lab4; a 390 px `scrollWidth` 390. «Crea l'istanza»: il job su lab4, primo passo «Porta il backup da sftp-a»,
    «il suo SHA-256 è quello dei suoi fatti», poi i passi di oggi: 41 s, `acme-back` in funzione (`/web/login`
    200). La cartella del job sparita alla fine.
  - **Il riavvio.** `systemctl restart omniacli` su lab4 appena nasce la cartella del job: il job «fallito» con «…
    Riprova dal centrale»; la cartella tolta all'avvio. Il nome riservato nel workspace restava (`acme-mid`): ora
    all'avvio si libera (`offsite_restore_freed`, nel registro), e la stessa richiesta dal centrale con lo stesso nome
    è riuscita (43 s). Il log del job tiene solo le righe salvate prima del riavvio.
  - **Per valore** (password e chiave di `sftp-a`): 0 file di lab4 (`/var/lib/omniacli`, `/etc/omniacli`,
    `/var/log`, `/root`, `/tmp`, `/home`, `/var/lib/omniacli-storage`), 0 righe del journal; `destinations.yaml` di
    lab4 uguale byte per byte. Sul centrale solo `machine-destinations/lab3.json`. Nei registri: sul centrale chi,
    la macchina della copia, quella che riceve e il job, con `on_behalf`; su lab4 il collegamento `s6central`,
    `on_behalf` admin, la destinazione e il file.

## Com'è nel codice (fetta 7)

Fetta 7, «Caricamento», sul ramo `ad016-s7-upload` da `f8434d3` (fette 1-6 e il monitor già in `carlo_dev_2026`).

- **Dove sta un caricato nella regola di Carlo.** Né automatico né a mano: un caricato è il file di chi l'ha caricato
  (UX-016 §9.5) e **scade**, qui e fuori sede, a 30 giorni (D4). Non ruota per conto (non è un automatico), e non
  resta per sempre (la risposta 2 del 25/11 vale per i backup e gli archivi fatti a mano di un'istanza). È una
  costante sola, `offsite.UPLOAD_KEEP_DAYS` (30), e `IMPORT_KEEP_DAYS` la legge (era 7).
- **Il modulo.** `offsite.UploadArea`: l'area di importazione di un workspace letta dalla coda come un'istanza.
  La cartella là è `_uploads-<tag>/<workspace>` (`destinations.instance_folder`; `offsite.uploads_server`, dopo la
  revisione), i fatti dicono server `_uploads-<tag>`, ruolo il workspace, tipo `uploaded`, e come momento quello del caricamento (il file qui), mai la data nel nome.
  `upload_effective`: solo la predefinita della macchina, mai una destinazione di un workspace, dal suo `since`.
  `pending`, `start`, `scan` (il giro dei 10 minuti prende anche le aree), `copy`, `learn`, `places_of`, `used` e
  `delete_copies` la conoscono. Una copia dei caricati è presente solo con i suoi fatti: nessuna è «del rilascio
  di prima».
- **Il job della copia** è del workspace (`workspace=`, nessuna istanza, `offsite.LOCK`). Si chiama «Off-site copy
  of <file> to a destination of the server» per chiunque lo legga, e rclone gira senza il job
  (`destinations.upload(quiet=True)`): né la riga di comando né l'uscita finiscono nel log. Un errore passa da
  `destinations.hidden`, che è il corpo di `offsitestopped.hidden` spostato lì. Lo stesso `hidden` vale ora anche per
  gli errori dei fatti e della rotazione detti a una persona di workspace (prima `_hidden`, che non toglieva le
  impostazioni). Lo SHA-256 lo scrive la copia, a priorità minima (un caricamento da 50 GB non lo aspetta), o il PUT
  di MCP che l'ha già letto. «Se fallisce, avvisa» non parte mai per un caricato.
- **Quando parte.** A caricamento finito (pagina, PUT di `upload_backup`, `/api/imports/receive` da un
  collegamento): `upload_copied` toglie una ricevuta rimasta di un file con lo stesso nome e avvia la copia. La
  risposta della pagina dice in più `expires` e `offsite` (`{destination, hidden, job}`, `null` senza predefinita).
  Lo dice anche quella del PUT. Mai un rifiuto per la copia (vincolo 7). Senza predefinita il caricato non è da
  guardare.
- **Scadenza fuori sede** (`expire_in`, `expire_uploads`). Si cancellano le copie in `_uploads-<tag>/<ws>` (i workspace di
  questa macchina) più vecchie di 30 giorni secondo l'ora dell'elenco della destinazione, solo di questa macchina
  (i fatti, letti una volta). Succede dopo ogni copia di un caricato, nella destinazione della copia, e ogni ora
  (`uploads_expired`, nello sweep delle aree) in ogni destinazione della macchina, la predefinita di adesso e quelle
  di prima. Ogni cancellazione va nel registro.
- **Elimina.** `imports/delete`, se la ricevuta nomina una copia (fatta o in corso), è un job sotto `offsite.LOCK`
  (una copia in corso finisce prima): cancella la copia (nessuna di un'altra macchina, altrimenti niente e il file qui
  resta), poi il file. Nel registro «delete off-site copy» e «delete backup», con il workspace. La domanda dice
  «… e la sua copia fuori sede?», senza casella (UX-016 §9.5). Senza copia si cancella subito, come prima.
- **Pagina.** `/api/imports/places` dice in più `offsite` e `server` (vuoto per una persona di workspace). Il dialogo
  ha la riga «Resta 30 giorni su questo server e una copia cifrata va in sftp-a, la sua destinazione predefinita; poi
  si cancellano da sole.» (P2: «… va fuori sede»). Senza predefinita, in `warn-line`: «Nessuna destinazione
  predefinita su lab1: il file resta solo qui, 30 giorni.» (P2: «Nessuna copia fuori sede: …»). Alla fine:
  «Caricato: … Resta fino al 31/12/2026; la copia in sftp-a è in corso.» con il link al job. La riga ha `places`. Il
  campo Server, quando c'è una macchina sola, ora nasconde anche il suo aiuto, prima rimasto da solo sopra Workspace.
- **Il centrale** (fette 5-6): `offsitestopped.known_folders` aggiunge alle cartelle dell'inventario
  `_uploads-<tag>/<workspace>` (il tag dall'id dell'istantanea) per ogni workspace che l'inventario nomina, solo nelle destinazioni della macchina. Così
  `said_rows` ha le righe «Caricato» (`uploaded: true`, tipo `uploaded`) di una macchina ferma, e `facts_of` le
  accetta per Scarica e per il ripristino altrove. La macchina che riceve accetta l'origine `_uploads-<tag>/<workspace>`.
  Limite: un workspace senza istanze sulla macchina ferma non è nell'inventario, quindi i suoi caricati non sono
  righe.
- **Prova.** `tests/test_offsite_upload.py` (6 test, tutti rossi prima del codice:
  `AttributeError: module 'omniacli.offsite' has no attribute 'UPLOADS'` e le chiavi mancanti). Cambiati con la fetta:
  `test_from_backup.py` (30 giorni al posto di 7), il finto rclone di `test_destinations.py` (con
  `FAKE_RCLONE_REAL_MTIME` dice l'ora vera di ogni file).
- **Il lab (01/12/2026)**, codice del ramo su lab3, solo lab3 (lab4 era di un altro agente). SFTP usa e getta
  `s7-sftp` (172.30.0.37) come `sftp-s7`, predefinita di lab3. Due utenti di prova (`s7admin` admin, `s7mario` admin
  del workspace `acme`, con la verifica in due passaggi che la macchina chiede). Playwright dal browser, in italiano,
  1440 e 390 px, schermate in `scratchpad/ad016s7/`.
  - **Criterio 9 con la predefinita**: il dialogo dice «Resta 30 giorni su questo server e una copia cifrata va in
    sftp-s7…»; a fine caricamento «Resta fino al 31/12/2026; la copia in sftp-s7 è in corso. il suo job»; la riga
    «Caricato · Macchina ✓ · sftp-s7 ✓», `title` «si cancella da solo il 31/12/2026»; sulla SFTP
    `s7copies/_uploads/acme/acme-s7.zip.ocpf` e `.facts` (la cartella di prima della revisione); voci della campanella di lab3 2 prima e 2 dopo.
    `scrollWidth` 390 al telefono.
  - **Criterio 9 senza predefinita**: su lab3 stesso, tolta la predefinita, non su lab4. Il dialogo dice «Nessuna
    destinazione predefinita su lab3: il file resta solo qui, 30 giorni.», il pulsante Invio è attivo con un file
    scelto, la fine dice «Resta fino al 31/12/2026, solo qui.», 0 voci nuove nella campanella.
  - **P2 (s7mario)**: «… una copia cifrata va fuori sede…», la riga «Macchina ✓ · Fuori sede ✓», il job «Off-site
    copy of acme-s7-old-2.zip to a destination of the server» visibile a lui. Contati per valore nel DOM della pagina
    Backup, nel JSON di `/api/backups` e `/api/imports/places`, nel JSON e nella pagina del job: 0 `sftp-s7`, 0 la
    password, 0 `172.30.0.37`, 0 `s7copies`, 0 `vault`.
  - **Scadenza**: la copia di un caricato portata a 31 giorni fa (`touch` sulla SFTP); al caricamento dopo, il suo
    job ha «--- delete acme-s7-old.zip.ocpf on a destination of the server: uploaded more than 30 days ago» e le
    altre copie restano.
  - **Elimina**: la domanda «Eliminare il file caricato acme-s7.zip e la sua copia fuori sede? Non si annulla.», il
    job «--- delete acme-s7.zip.ocpf on a destination of the server», poi il file qui. Nel registro di lab3 le due
    righe con `workspace: acme`. A predefinita tolta, Elimina ha cancellato le copie anche da `sftp-s7`, la
    predefinita di prima, perché la ricevuta la nomina.
  - **Pulizia**: caricati, ricevute, destinazione, utenti, loro sessioni e secondo fattore tolti da lab3; il
    container SFTP rimosso. lab3 resta col codice del ramo.
- **Dopo la revisione di `6036e0b`** (`tests/test_offsite_upload_review.py`, 8 test rossi su `6036e0b`):
  - **una cartella per macchina**: `_uploads-<tag>/<workspace>`, con `<tag>` le prime 16 cifre di uno SHA-256 dell'id
    della macchina (mai l'id né il nome: la cartella si vede nella Dropbox del cliente). Due macchine con un workspace
    dello stesso nome sulla stessa destinazione non si scrivono più sopra un caricato dello stesso nome, e la cache dei
    proprietari dell'una non cancella la copia dell'altra. Una macchina clonata (stesso id) resta il caso di fetta 3;
  - **il job di una copia scade solo il suo workspace**: non nomina mai i file di un altro. Ogni scadenza, del job o
    dell'ora, va nel registro con il suo `workspace` (`OffsiteQueue.upload_deleted`), la destinazione detta «a
    destination of the server»;
  - l'avviso «… were not looked for in …» passa da `destinations.hidden`;
  - **l'ora** non gira mentre un job tiene o aspetta `offsite.LOCK` (`copies_busy`), e rilegge ogni copia appena
    prima di cancellarla (`_still_old`). Elenca solo `_uploads-<tag>` e solo nelle destinazioni dove questa macchina
    ha copiato un caricato (`offsite-uploads.json`, 600, nel purge); quella che resta vuota esce dall'elenco finché un
    caricato non ci torna;
  - una copia **senza fatti** più vecchia di 30 giorni nella cartella della macchina (un caricamento interrotto) se
    ne va anche lei: la cartella dice che è sua, le ricevute qui sono già andate con il file a 30 giorni;
  - **Elimina con la destinazione che non risponde**: il file qui se ne va lo stesso, come chiesto, e il job finisce
    con l'avviso «… it is deleted by itself 30 days after it was copied». La copia scade da sola con l'ora. Una copia
    di un'altra macchina (`offsite.NotThisMachine`) ferma ancora tutto, il file qui resta;
  - una ricevuta che non si scrive (disco pieno) non fa più di un caricato tenuto un errore 500: la copia la prende
    il giro.
- **Non provato sul lab**: la macchina ferma e il ripristino altrove di un caricato (servono il centrale e una
  seconda macchina; lab4 non era mio): solo nei test. Lo sweep orario `uploads_expired` è provato solo nei test; sul
  lab la scadenza è passata dalla copia dopo.

## Com'è nel codice (fetta 8)

Fetta 8, «La prima domenica», sul ramo `ad016-s8-sunday` da `f8434d3` (fette 1-6 e il monitor in `carlo_dev_2026`).

- **Il giro.** `Scheduler.run` nel giorno della prova (`verify_weekday`) chiede `schedules.first_of_month`: la prima
  volta di quel giorno nel mese (giorno ≤ 7) e un backup che la coda copierà (`OffsiteQueue.sunday`: la destinazione
  effettiva, fatto qui, nato dopo il suo `since`, non ancora copiato) non prova il file qui. Scrive nella ricevuta del
  backup `try_from: {destination, run, job}` e nel log «--- Restore try from the copy in <dest>: after its copy»
  («Prova di ripristino dalla copia in …: dopo la sua copia»). Senza copia da fare (nessuna destinazione, staging,
  istanza ferma) prova il file qui come le altre settimane. Le altre domeniche niente cambia.
- **La prova** è un job suo sull'istanza (`OffsiteQueue.start_try`, «Restore try of <file> from its copy in <dest>»),
  avviato dal job della copia appena la copia c'è (`try_after`, nel suo log «Restore try from this copy: job …»).
  Tiene `TRY_LOCK` (uno scarico alla volta sulla macchina) e il lock dell'istanza solo intorno a `backupcheck.verify`
  (dopo la revisione di `06f5dc1`: prima lo teneva per tutto lo scarico). I passi: i fatti
  della copia (una copia di un'altra macchina non si prova); lo spazio; «--- Bring the backup from <dest>» («Porta il
  backup da …») con `offsiterestore.bring` in `<backups>/.offsite-try-<job>` (700); poi `backupcheck.verify` con
  `kept` = il file qui: lo SHA-256 del decifrato contro la ricevuta del file qui (o contro i fatti, se il file qui non
  c'è più), poi `verify_backup` come oggi. La cartella si toglie alla fine, qualunque fine.
- **Lo spazio**: `max(2 × dimensione, dimensione + unpacked) + 1 GB` liberi sul disco dei backup (la copia e il
  decifrato, poi il decifrato e quello che la prova scompatta). `unpacked` lo dicono i fatti delle copie dalla fetta 6;
  per una copia più vecchia vale la sua dimensione. Se non basta: avviso, prova sul file qui, job «con avvisi» (una
  cosa da guardare della mappa e della campanella).
- **Copia fallita**: la prova non la aspetta. Alla prima copia fallita la prova parte sul file qui, con l'avviso «The
  copy to <dest> did not come: the try is on the file here»; la copia rifatta dopo dal giro non riapre la prova.
- **Errore di decifratura o SHA-256 diverso**: il job fallisce; «Se fallisce, avvisa» degli automatici parte una volta
  dal job della prova (`tell`, «restore try from the off-site copy failed on …»); la riga della pianificazione prende
  l'esito (`ScheduleHistory.tried`, «Restore try from the off-site copy failed: …»), come per la copia; il job fallito
  è una cosa da guardare.
- **L'esito** va nella ricevuta del file qui: `verified` con `from: <dest>`. Pagine, REST e MCP leggono
  `backupcheck.public`: `from_copy: true`, mai il nome (vincolo 8). La pastiglia di quella copia ha `tried` (il
  momento) e nel `title` «… · ripristino provato da questa copia il 06/12/2026»; finché il file qui c'è.
- **Riavvio.** La prova si può rifare (le credenziali sono in `destinations.yaml` di questa macchina): niente
  `if_interrupted`. Un job interrotto lascia `try_from` nella ricevuta; il giro (`tries_due`, in `scan`) la riavvia, e
  la riga della pianificazione segue il job nuovo. All'avvio `sweep` toglie le cartelle `.offsite-try-*` rimaste.
  Fermata da una persona, la prova finisce lì.
- **L'orologio di prova.** `OMNIACLI_TEST_TODAY=AAAA-MM-GG` nell'ambiente del servizio dà ai giri il loro giorno
  (`schedules.today`); niente altro lo legge. Serve al criterio 12 «su richiesta»: «Esegui ora» della pianificazione
  con l'orologio sulla prima domenica.
- **Nessuna route nuova**: niente in `SENSITIVE_READS`, `capabilities.ROUTES`, REST o MCP. `verified` di
  `/api/backups`, della scheda, della pianificazione e di MCP (`diagnose_instance`) passa da `backupcheck.public`.
- **Corretti per strada** (dal lab): `offsitestopped.hidden` sostituiva le parole una dopo l'altra, e l'utente SFTP
  `vault` dentro il nome `s8-vault` dava «s8-s8-vault» (e a un workspace «s8-a destination of the server»): ora una
  passata sola, la più lunga prima, il nome fra le parole. La fine di un job di prova non è più presa per la fine di un
  job che ha fatto un backup (il backup del giro, nato nello stesso secondo, finiva nel suo log come «Off-site copy:
  job …»). In italiano l'errore di decifratura, «--- notified» e «--- not notified».
- **Prova.** `tests/test_offsite_sunday.py` (13 test; su `f8434d3` non passa nessuno: `schedules.TEST_TODAY` non c'è;
  quelli di `hidden`, della fine del job e dell'italiano rossi sui commit prima della loro correzione).
- **Il lab (01/12/2026)**, col codice del ramo su lab4 (lab3 non toccato). Un SFTP usa e getta (`s8-sftp`,
  172.30.0.38 sulla rete `omnia-lab`) è `s8-vault`, predefinita di lab4; `acme-odoo` (Odoo 19 vero, workspace
  `acme`) con i backup automatici, la prova e «Se fallisce, avvisa» (senza SMTP). Orologio di prova con un drop-in di
  systemd. Playwright come admin di lab4, «Esegui ora» dalla pagina Pianificazioni, 1440 e 390 px (schermate in
  `scratchpad/ad016s8/`):
  - **Prima domenica** (06/12/2026): il giro in 2,2-3,5 s, nel log «Prova di ripristino dalla copia in una
    destinazione del server: dopo la sua copia» e nessuna prova del file qui; la copia, poi il job della prova: «Prova
    dalla copia in una destinazione del server», «Porta il backup da …», 773.624 byte decifrati, «il suo SHA-256 è
    quello del backup fatto qui», ripristino provato (27 moduli), 6-7 s. Il nome è «una destinazione del server»
    perché `acme-odoo` è di un workspace e `s8-vault` della macchina (vincolo 8). La pastiglia `s8-vault` della
    pagina Backup e della scheda Backup: `title` «s8-vault · SFTP · copiata il 01/12/2026 01:24 · cifrata · ripristino
    provato da questa copia il 01/12/2026». Riga della pianificazione «riuscito». Cartelle `.offsite-try-*` dopo: 0.
    `scrollWidth` 390 al telefono (job e scheda).
  - **Seconda domenica** (13/12/2026): la prova del file qui dentro il giro, nessun job della prova, la pastiglia
    senza «ripristino provato».
  - **Un byte cambiato** nella copia sull'SFTP dopo la copia e prima della prova (la prova in attesa del lock
    dell'istanza, tenuto da una prova a mano di un backup più vecchio): il job della prova «fallito» con «… non si
    decifra con la chiave di una destinazione del server: un'altra chiave, o la copia è danneggiata»; una sola riga
    «--- non avvisati: nessun server SMTP…» (un tentativo); la riga della pianificazione «failed» con «Restore try from
    the off-site copy failed: …»; il job fra le cose da guardare (`job_failed`).
  - **Per valore** (la password di `s8-vault`): 0 file di lab4 fuori da `destinations.yaml`, 0 righe del journal;
    0 job con l'indirizzo dell'SFTP o `vault@`.
- **Dopo la revisione di `06f5dc1`** (`tests/test_offsite_sunday_review.py`, 8 test, e 3 in più in
  `test_offsite_sunday.py`, rossi prima della correzione):
  - **La copia di un workspace verso la destinazione della macchina** (fetta 2) non nomina più dove sta: `ops.run`
    prende `redact`, applicato alla riga `$` e a ogni riga che rclone stampa; `destinations.rclone` lo passa;
    `upload` lo dà quando il job dice la destinazione come «una destinazione del server». Cartella, host, utente e
    ogni impostazione diventano quel nome, anche nell'errore. Su lab4 (01/12/2026, un SFTP usa e getta con utente
    `vaultkeeper` e cartella `vaultcopies`, un backup a mano di `acme-odoo`): la copia riuscita e quella fallita con
    l'SFTP fermo («dial tcp una destinazione del server:22: … no route to host») hanno 0 volte l'indirizzo, l'utente,
    la cartella e il nome della destinazione nel file del job.
  - **Una funzione sola**, `destinations.hidden` (con la fetta 7): le parole, il nome fra loro, dalla più lunga in un
    segnaposto, poi il segnaposto nel nome. Nessun pezzo resta di un host che contiene un'impostazione.
  - **La prova tiene l'istanza solo per il ripristino**: schedule, aggiornamenti e consegne non aspettano uno scarico.
  - **Una richiesta non resta appesa**: senza la copia dopo `TRY_WAIT` (24 ore), o se la destinazione chiesta non è
    più quella dell'istanza e niente la copia lì, il giro prova il file qui con l'avviso.
  - **Fermata o rifiutata prima di cominciare** (`try_ended`, un ascoltatore della fine dei job): la richiesta se ne
    va; una rifiutata (istanza ferma per uno spostamento) scrive il fallimento nella ricevuta e avvisa.
  - **Ogni errore** dello scarico (anche `OSError`) è un fallimento scritto e detto, senza dove sta la destinazione.
  - **L'orologio di prova** si dice: un avviso nel log del servizio all'avvio, una riga «--- test clock: …» in ogni
    giro.
  - **Una prova dalla copia al giorno**: se la pianificazione scatta più volte la prima domenica, dalla seconda prova
    il file qui (`ScheduleHistory.from_copy`).
- **Resta da guardare.**
  - Una prova fallita per mese è una cosa da guardare a sé: in lab tre prove fallite di fila sono tre voci (titoli
    diversi, uno per file).
  - Il caso «poco spazio» e la copia fallita sono provati nei test, non nel lab.

## 11. Alternative scartate

- **B. Il centrale fa le copie.** Ogni notte 16 GB passerebbero dal VPS, e senza centrale niente andrebbe fuori sede, contro AD-017 17.4 e AD-018 18.7.1.
- **C. Un archivio unico per tutte le macchine.** È la prima versione di UX-016, scartata da Carlo il 23/11 (D1).
- **D. Il centrale come canale dei byte di un ripristino.** Il motivo è in 16.6.
- **Il nome della macchina nella cartella della copia.** Si vedrebbe in chiaro nella Dropbox del cliente; l'id cifrato nei fatti dà la stessa unicità (contratto, unicità).
- **Cifrare in flusso verso `rclone rcat`** per non tenere la copia cifrata temporanea. Toglierebbe il doppio spazio, ma con rclone vecchi un caricamento interrotto e la sua ripresa cambiano per tipo di destinazione. Resta la copia temporanea di oggi con il controllo dello spazio; si riapre se la fetta 0 trova macchine col disco stretto.
- **Un `agent_api` 5.** Farebbe perdere le pagine del centrale alle macchine a 3, per campi che sono solo aggiunte.

## Non verificato

- I numeri veri di una notte (dimensioni, velocità): l'ipotesi è di UX-016, la misura è la fetta 0.
- La versione di rclone sulle macchine, e se scrive in place su SFTP e FTP: decide quanto conta il vincolo 3 per le copie di prima.
- Il tempo di un elenco ricorsivo con 500-1.200 oggetti (copie e fatti): atteso 1-3 s (UX-016 «Non verificato»). Se supera 5 s, la riga della destinazione dice «non risponde» fino alla lettura in background.
- (Provato dalla fetta 6: il piano di `restore_new` si fa dai fatti; lo spazio di una copia di prima della fetta 6 si stima dalla sua dimensione.)
- Una macchina che non risponde affatto (la connessione appesa, non rifiutata): provata solo nei test (`test_a_machine_that_hangs_has_its_rows_within_seven_seconds`, righe in ≈ 5 s). Il criterio 7 con `docker stop lab3` (fetta 6) passa da un tunnel SSH che muore con la macchina e rifiuta subito.
- Il trattamento dei dati: i backup dei clienti in una destinazione dell'integratore e le credenziali delle loro destinazioni sul VPS (16.4) vanno controllati prima di accendere l'interruttore su ber e ridix (UX-016 «Non verificato», AD-018 18.6.7).
- Che nessuna macchina abbia oggi due server con lo stesso nome nella stessa cartella di una destinazione condivisa: fetta 0.

## Tracciabilità

UX-016 seconda versione (23/11/2026), §11-12 e §20, e le risposte di Carlo del 23/11. AD-017 (17.2 contratto, 17.4 centrale fermo, 17.4.3 backup cifrato, 8.4 niente cache), AD-018 (fetta 1 export interno, 18.6.5 segreti a riposo, 18.7.1 i dati non passano dal VPS), AD-014 (spostamento e destinazioni del workspace sull'host). Codice letto: `destinations.py`, `schedules.py` (`BackupStep`, `Scheduler.run`), `ops.py` (`backup_into`, `backup_before_update`), `jobs.py` (lock per istanza, momenti `begin`/`end`), `backupcheck.py`, `pullcrypto.py`, `centralbackup.py` (`INVENTORY`), `app.py` (`backup_schedule_save`, `remote_of`, `remote_backup_fetch`, `destination_save`, `backups_list`, `backup_of` della mappa, `restore_new`, `IMPORT_KEEP_DAYS`). Nessun `TS-NNN`, `T<n>`/`HT<n>`.
