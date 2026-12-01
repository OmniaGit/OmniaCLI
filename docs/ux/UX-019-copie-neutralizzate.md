# UX-019 — La copia neutralizzata: un'istanza che non si presenta come «Produzione»

Stato: contratto di design, prima della build. Origine: Carlo, 01/12/2026: «charles deve sempre e solo creare instanze neutralizzate». Su 2026.1.5536 `restore_new_instance(…, neutralize=true)` neutralizza (il job scrive «Neutralization finished»), ma la pagina del server mostra «✓ Produzione» e l'istanza prende ogni regola di una produzione. Lo implementa chi tocca `server.html`, `_environments.html`, `_servers_part.html`, `instances.html`, `users.html`, `workspace.html`, `omniacli/i18n/it/*.json`, le righe della REST (`/api/v1/instances`) e di MCP (`list_servers`, `read_server`). Valgono UX-001…018, in particolare UX-008 §5 (lo staging, il suo badge, la sua posta) e UX-017 §5.7 (badge, token): questo contratto li applica e non li ripete.

## 0. Gate

UI non banale: **no** per gli schermi (un badge e una casella), **sì** per il rischio: una copia di dati veri scambiata per la produzione è il caso in cui qualcuno lavora o fa lavorare sul posto sbagliato. Il contratto fissa **una parola, dappertutto la stessa**, e **una casella** nel dialogo del token.

## 1. Persone

| Persona | Nel codice | Device | Cosa conta |
|---|---|---|---|
| P1 Admin della macchina (Carlo) | `is_admin`, non `scoped` | desktop 1440×900, telefono 390 | distinguere a colpo d'occhio la produzione dalle copie; dare a un assistente un token che non può fare una produzione |
| P2 Admin del workspace | `scoped` | desktop, telefono | lo stesso, sulle sue istanze |
| P5 Assistente (Charles) | token, MCP e REST | — | leggere `kind` e non confondere la copia con la produzione; ricevere un rifiuto chiaro |

**Lavoro primario**: «questa istanza è la produzione o una copia?», in un secondo, sullo stesso punto di ogni schermo dove oggi c'è «Produzione».

## 2. Il badge

| | Produzione | Staging | **Copia neutralizzata** (nuovo) |
|---|---|---|---|
| Classe | `badge ok` (✓) | `badge info` (ⓘ) | `badge info` (ⓘ): è una copia, come lo staging; nessun token nuovo |
| Testo | Produzione | Staging | **Copia neutralizzata** |
| `title` | «L'istanza su cui lavorano i suoi utenti» | «Una copia datata e neutralizzata di una produzione» | «Una copia ripristinata da un backup e neutralizzata: azioni pianificate spente, la sua posta non esce. Non è una produzione.» |
| `kind` (REST, MCP, modello) | `production` | `staging` | **`neutralized_copy`** |

Dove compare, al posto esatto di «Produzione» (mai accanto):
1. la testata della pagina dell'istanza (`server.html`, `h1`);
2. la riga dell'istanza in «Ambienti e deploy» (`_environments.html`, `env_badge`), con `data-env-kind="neutralized_copy"`;
3. la riga della Dashboard (`_servers_part.html`);
4. la riga della pagina Istanze (`instances.html`), dove oggi una produzione non ha badge: la copia lo ha, come lo staging;
5. REST `GET /api/v1/instances[/{server}/{role}]`: `kind`; MCP `list_servers` (`kind` per istanza) e `read_server` (`kinds`).

La copia non ha genitore: niente «↳», niente «Staging di …», niente «Ricostruisci…».

## 3. Cosa non si mostra (HIDE)

- «Nuovo staging» sulla pagina di una copia (si fa uno staging di una produzione, non di una copia): anche `create_staging` (MCP) e `POST /api/v1/instances/{server}/stagings` lo rifiutano, 409.
- «Ricostruisci…» (non ha una produzione da cui ripartire).
- L'avviso «non fa backup da sé» sulla pagina Istanze (una copia, come uno staging, non lo chiede).
- Nessuna azione «Fai diventare produzione» (decisione D2, §6).

## 4. La casella del token

In Impostazioni › Utenti › API e assistenti AI (e nei token di un workspace), nel dialogo Modifica… / Nuovo token, sotto «Un token di una CI»:

- casella **«Solo copie neutralizzate»**, `title`: «Ogni istanza che questo token fa o carica da un backup o da una copia di un collegamento è neutralizzata: neutralize=false è rifiutato (403).»;
- nella lista, accanto al nome, `badge warn` **«Solo neutralizzate»** con lo stesso `title`.

Campo JSON e YAML: `neutralized_only`. Il rifiuto: HTTP 403, codice `neutralized_only`, testo «The token X makes neutralized copies only: … with neutralize=false is refused. Ask again with neutralize=true.»; in MCP lo stesso testo con il prefisso `neutralized_only:`. Ogni rifiuto va nel registro degli accessi (NIS 2).

## 5. Le regole di una produzione su una copia

| Regola | Copia neutralizzata | Perché |
|---|---|---|
| Conferma col nome, livello admin, mai un token CI | **no**: come uno staging | non è la produzione: è ciò su cui si prova |
| Backup | a mano e pianificati sì; nessuna copia fuori sede; nessun avviso «non pianificato» | come uno staging: si rifà da un backup |
| PITR (ripristino a un minuto) | **rifiutato** l'avvio | nessun dato da recuperare al minuto; il WAL occupa il disco del cliente |
| Allarmi del monitor | come uno staging: «non risponde» se il servizio dice che gira; fermata apposta non è un guasto | |
| Posta | catturata dal servizio di posta del progetto (se il modello lo ha) **e** bloccata dal server finto `invalid` che scrive `odoo neutralize`; conteggiata come trattenuta | doppia barriera |
| Aggiornamento automatico, deploy al push | permessi, come uno staging | |
| Replica di lettura | rifiutata, come uno staging | |
| Spostamento, consegna | **permessi** (uno staging no): il segno viaggia in `instance.json` | non c'è una produzione da cui rifarla |
| Ripristino di un backup sopra | **sempre neutralizzato**, qualunque cosa si chieda; il job dice perché | il segno sopravvive |

## 6. Decisioni

- **D1** Una copia è registrata in `stagings.json` con `kind: neutralized_copy` e senza `parent`, e segnata in `instance.json` (`neutralized_copy: true`). Il primo dà tutte le regole di uno staging senza riscriverle; il secondo viaggia con la cartella (spostamento, consegna) e ricrea il primo all'avvio e a ogni scrittura dei server.
- **D2** (raccomandata) Una copia **non** si trasforma in produzione: chi vuole una produzione da quel backup la crea con `neutralize=false`, con un token o una persona senza «Solo copie neutralizzate». Alternativa: un'azione admin «Fai diventare produzione…», con conferma del nome e registro; rimandata.
- **D3** Il token «Solo copie neutralizzate» è per token. Per macchina: non ora (bloccherebbe anche il ripristino d'emergenza di una produzione vera su quella macchina). Il segno di un token di un workspace lo toglie anche l'admin di quel workspace, dalla pagina del workspace: è il suo token, e resta così (voluto). Il segno viaggia con il token: nello scope della casa (header `x-omniacli-scope`), nei token serviti dal pannello centrale, nell'import e nel passaggio delle identità (l'anteprima dell'import lo dice), e in ogni chiamata di un collegamento (header `x-omniacli-neutralized-only`: la macchina di là rifiuta anche lei). Lo stesso token non riceve un workspace (`receive_workspace`, il suo passaggio) e non riporta indietro un'istanza spostata (`move_back` prepare e complete): portano qui produzioni non neutralizzate.
- **D4** `restore_new_instance` con `neutralize=true` dà la cattura della posta come uno staging (UX-008 §5.3) e la scheda Posta.

## 7. Criteri di accettazione

| # | Controllo | Soglia |
|---|---|---|
| A1 | Pagina dell'istanza di una copia, 1440 e 390 | `h1` con «Copia neutralizzata», **0** «Produzione» nella testata e nella riga di Ambienti |
| A2 | Dashboard e Istanze | la riga della copia con il badge, **0** «↳» |
| A3 | REST e MCP | `kind == "neutralized_copy"`; per la produzione `production`, per lo staging `staging`, per il test `test` |
| A4 | Modello della pagina (`/api/pages/server`) | lo stesso badge disegnato dal modello (parità con `OMNIACLI_PARITY=1`) |
| A5 | Token «Solo copie neutralizzate» | `neutralize=false` → 403 / `neutralized_only` in MCP e REST, e una riga nel registro degli accessi; `neutralize=true` → il piano o il job |
| A6 | Il segno | dopo un riavvio di OmniaCLI (stagings.json perso, `instance.json` resta) la copia è ancora copia; un ripristino con `neutralize=false` sopra la copia è neutralizzato |
| A7 | Telefono 390 | nessuno scorrimento orizzontale; il badge va a capo con il titolo |

**Smell che fanno FAIL**: «Produzione» accanto a «Copia neutralizzata»; un colore nuovo per il badge; un dialogo del browser per il rifiuto; un rifiuto senza riga nel registro.

## Tracciabilità

Branch `neutralized-copies` da `carlo_dev_2026` (1510ec0). Test: `tests/test_neutralized_copies.py`.
