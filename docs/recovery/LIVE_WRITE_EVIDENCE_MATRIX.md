# LIVE WRITE EVIDENCE MATRIX

> **CORRECTED.** The first version of this audit used baseline `0290fe9`
> and concluded that most write mechanics were `MOCK_INFERRED`. That was
> wrong, and wrong in the direction that matters: two EARLIER commits were
> run by the developer against real MCMA dossiers and worked.
>
> ```
> MODE NORMAL   live-tested golden   9a2c57c
> PEC           live-tested golden   8e5e4e6
> ```
>
> The DOM interactions in those commits are not inferences. They are
> recorded behaviour of the real portal, confirmed by a successful run.
> The sections below are re-classified accordingly.
>
> The golden commits establish DOM behavior. The later MCMA capture below
> adds network evidence for navigation and reads. The row write requests
> and their responses still need verification.

## Evidence levels (revised)

| Level | Means |
|---|---|
| `LIVE_TESTED_DOM_BEHAVIOR` | Present in `9a2c57c` or `8e5e4e6` and exercised in a successful real-portal run. |
| `RECOVERED_NETWORK_EVIDENCE` | The golden code observed an actual request/response. |
| `MANUAL_NETWORK_CAPTURE` | The operator observed the request or response in the browser during normal use. |
| `PORTAL_SOURCE_EVIDENCE` | The supplied portal HTML defines the behavior or configures an endpoint. |
| `UNCONFIRMED_NETWORK_DETAIL` | A wire-level fact nobody captured -- method, body keys, response schema. |
| `MOCK_ONLY` | Exists solely in `mock_server.py` or fixtures. Never observed against SinAuto. |

A level is still never promoted. `expect_response(lambda r: "updateDevisDet" in r.url)`
is `RECOVERED_NETWORK_EVIDENCE` for *a response whose URL contains that
substring* and `UNCONFIRMED_NETWORK_DETAIL` for everything else about it.

---

## Mode Normal (`9a2c57c`)

| Fact | Level |
|---|---|
| `#VehRepareI` must be checked before the rubriques table appears | `LIVE_TESTED_DOM_BEHAVIOR` |
| Add control `a.btn-success:has-text('Ajouter'), a:has-text('Ajouter +'), a[onclick*='addRow']` | `LIVE_TESTED_DOM_BEHAVIOR` |
| Fallback `edataTable_RapportDet.addRow()` | `LIVE_TESTED_DOM_BEHAVIOR` |
| Unsuffixed `#IdRubrique`, `#MontantHT`, `#Taxe` + `name*=` fallbacks | `LIVE_TESTED_DOM_BEHAVIOR` |
| Select2 destroy → set → verify → change → reinit | `LIVE_TESTED_DOM_BEHAVIOR` |
| input/change/keyup + inline `onkeyup`/`onchange` + jQuery triggers | `LIVE_TESTED_DOM_BEHAVIOR` |
| Row save = 7th-column checkmark, Playwright click AND JS `tds[6]` | `LIVE_TESTED_DOM_BEHAVIOR` |
| AJAX redraw wait after save | `LIVE_TESTED_DOM_BEHAVIOR` |
| `CalculerMontantDommage` / `CalculerMntArrete` / `CalculerMontantTTC` / `CalculerMontantVetuste` invoked, plus the 10-selector event sweep | `LIVE_TESTED_DOM_BEHAVIOR` |
| Summary selectors `#MontantReparation`, `#MontantArrete`, `#BaseIndemnite`, ... | `LIVE_TESTED_DOM_BEHAVIOR` (read) |
| **`/SinAuto_MCMA/expertise/gestionExpert/createRapportDefDet` configured as the table's save URL** | `PORTAL_SOURCE_EVIDENCE` |
| Actual row write request, method, content type, complete body and response schema | `UNCONFIRMED_NETWORK_DETAIL` in the golden commit; now `MANUAL_NETWORK_CAPTURE` (see "row-write evidence (2026-12-28)" below) |
| `#normal_row_<tempId>`, `#IdRubrique_<tempId>`, `#MontantHT_<tempId>` | `MOCK_ONLY` |

The previous audit called the whole Mode Normal row lifecycle
`MOCK_INFERRED`. Only the *network* part deserved that. The golden write
was the DOM interaction, and it worked.

`#MontantChargeMutuelle` / `#MontantChargeSocietaire` remain READ-only.
The golden code wrote them directly; BUSINESS_RULES.md B.3 forbids it, and
that part was deliberately not ported. Golden commits define mechanics,
not business rules.

---

## Garage Conventionné / PEC (`8e5e4e6`)

| Fact | Level |
|---|---|
| Table `#DevisDetTableVal`, enumerated by displayed row | `LIVE_TESTED_DOM_BEHAVIOR` |
| `RUBRIQUE_MATCH_ALIASES` and exact → alias → substring(≥4) matching | `LIVE_TESTED_DOM_BEHAVIOR` |
| `used_indices`, all-or-nothing preflight before any mutation | `LIVE_TESTED_DOM_BEHAVIOR` |
| Re-locate the row by normalized label after every redraw | `LIVE_TESTED_DOM_BEHAVIOR` |
| Pencil `a.edit-row, a#Modifier, a[onclick*="editRow"], a[title*="Modifier"], i.fa-pencil` | `LIVE_TESTED_DOM_BEHAVIOR` |
| Unsuffixed `#MontantHTValide`, `#TaxeValide`, `#TauxVetusteValide`, `#MontantVetusteValide`, `#MontantTTCValide` | `LIVE_TESTED_DOM_BEHAVIOR` |
| Save `a.save-row, a:has(.fa-check), a[onclick*="saveRow"], a[title*="Enregistrer"], i.fa-check` | `LIVE_TESTED_DOM_BEHAVIOR` |
| `DevisCalculerMontantCharge()` + the 8-selector event cascade | `LIVE_TESTED_DOM_BEHAVIOR` |
| Summary `#DevisMontantTVA`, `#DevisMontantTTC`, ... | `LIVE_TESTED_DOM_BEHAVIOR` (read) |
| **A response whose URL contains `updateDevisDet` arrives after save** | `RECOVERED_NETWORK_EVIDENCE` |
| Its full path, HTTP method, content type, body keys, response schema | `UNCONFIRMED_NETWORK_DETAIL` |
| `#row_val_<id>`, suffixed input ids, `/_mock/pec/native_calculation`, `data-mock-only-*` | `MOCK_ONLY` |

---

## Still genuinely unconfirmed

1. The request and response for each Garage Conventionné row persistence
   call. (Mode Normal create, update and delete were captured 2026-12-28;
   see below.)
2. Category-specific TVA, vétusté and validation rules beyond the approved
   business rules and the individual observed examples.

## MCMA Mode Normal read evidence (2026-12-21)

| Observation | Evidence |
|---|---|
| Search from `/SinAuto_MCMA/expertise/frontExpert/` sent `POST /SinAuto_MCMA/expertise/FrontExpert/listeMissions` with `X-Requested-With: XMLHttpRequest` and URL-encoded fields `ReferenceCie`, `TypeMission`, `Modereparation` and `Matricule`. The captured search used the plate's serial-number prefix and left the other fields blank. | Manual network capture |
| The search returned 200 and a JSON body with an `aaData` array, advertised as `text/html; charset=UTF-8`. Each observed result supplied `IdSinistre` and `IdMission` as distinct digit strings, `ReferenceCie`, a space-padded `ReferenceMission`, `Matricule` and the repair mode. | Manual network capture |
| `GET /SinAuto_MCMA/expertise/gestionExpert/getSinistre/idSinistre/{idSinistre}/idMission/{idMission}/rubrique/gestionExpert-index` returned 302 to `/SinAuto_MCMA/expertise/gestionExpert/index`, which returned 200 HTML. | Manual network capture |
| The page loaded the selected form via `POST /SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/{idMission}` with an empty body and `X-Requested-With: XMLHttpRequest`. The response was a 200 HTML fragment. | Manual network capture |
| The form exposes `#IdSinistre__I`, `#IdMission`, `#ReferenceMission__S` and `#MatriculeVeh`. The two numeric IDs were distinct. The editable `#ReferenceDossier` was empty. | Portal source evidence |
| `POST /SinAuto_MCMA/expertise/gestionExpert/listeRapportDefDet` used form field `IdMission` and returned 200 with `{"aaData":[]}` for an empty mission. An existing mission returned rows with separate `IdRapportDefDet` and `IdRubrique`, a `LibRubrique` label, and `MontantHT`, `Taxe`, `MontantTTC`, `TauxVetuste` and `MontantVetuste` values. Amount strings in the sample had four decimal places, including `".0000"`. | Manual network capture |
| `#RapportDetTable` configures create, update and delete endpoints. Its edit callback assigns the form's `IdMission` to the row, and the success callback reloads the table. | Portal source evidence |

The dropdown response from
`/SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/` contained the
following 28 entries. Quoted labels preserve the observed spaces and
apostrophes. The evidence covers the observed MCMA catalog only.

| `IdRubrique` | `LibRubrique` |
|---|---|
| `1` | `"FOURNITURES CARROSSERIE (ORIGINES)"` |
| `2` | `"FOURNITURES CARROSSERIE (ADAPTABLES) "` |
| `3` | `"FOURNITURES CARROSSERIE (RÉCUPÉRABLES)"` |
| `4` | `"FOURNITURES MÉCANIQUE (ORIGINES)"` |
| `5` | `"FOURNITURES MÉCANIQUE (ADAPTABLES)"` |
| `6` | `"FOURNITURES MÉCANIQUE (RÉCUPÉRABLES)"` |
| `7` | `"MAIN D'OEUVRE CARROSSERIE "` |
| `8` | `"MAIN D''OEUVRE MÉCANIQUE"` |
| `9` | `"MONTANT TOTAL"` |
| `10` | `"FOURNITURES PEINTURE ET INGRÉDIENT (ORIGINES)"` |
| `11` | `"FOURNITURES PEINTURE ET INGRÉDIENT (ADAPTABLES) "` |
| `12` | `"MAIN D''OEUVRE PEINTURE "` |
| `13` | `"FOURNITURES ÉLECTRIQUES (D'ORIGINE)"` |
| `14` | `"FOURNITURES ÉLECTRIQUES (ADAPTABLES)"` |
| `15` | `"FOURNITURES ÉLECTRIQUES (RÉCUPÉRABLES)"` |
| `16` | `"PEINTURES ET INGRÉDIENTS"` |
| `17` | `"PASSAGE AU MARBRE"` |
| `18` | `"PARALLÉLISME ET ÉQUILIBRAGE"` |
| `19` | `"RÉPARATION VITRE"` |
| `20` | `"REMPLACEMENT VITRE"` |
| `21` | `"RÉPARATION PARE-BRISE"` |
| `22` | `"REMPLACEMENT PARE-BRISE"` |
| `23` | `"RÉPARATION LUNETTE ARRIÈRE"` |
| `24` | `"REMPLACEMENT LUNETTE ARRIÈRE"` |
| `25` | `"COLLE"` |
| `26` | `"KIT DE COLLE PB ET LA"` |
| `27` | `"KIT DE COLLE VITRE"` |
| `28` | `"MAIN D'OEUVRE ÉLECTRIQUE"` |

All 28 IDs match the domain catalog. Labels for 3, 10, 11, 13–15, 26 and 27
still differ after normalization. Select and reconcile rows by
`IdRubrique` where the portal supplies it. Use normalized labels only as
a fallback for display evidence. The current canary's label matching cannot
recognize rubrique 3 from the observed label alone. Keep 10, 11 and 16
distinct. The planner already excludes 9 from line assignment. The portal's
behavior when 9 appears alongside detail rows still needs verification.
The dropdown does not establish tax rates, depreciation rules or which
entries are eligible for a given workflow.

The current reader sends two form fields, expects a JSON `data` array and
uses `IdMission` in the sinistre position of a one-ID link. An offline
reproduction confirmed three independent mismatches. The exact route
contract denies the observed four-field POST. The search parser yields no
candidates for `aaData` while returning one for the same row under `data`.
The current mission ID validator also rejects the captured string type.

The next end-to-end test is a sanitized Playwright replay of the exact
search, 302 and form load, before a workstation dry-run. A prefix search
may return multiple rows. Require a unique match using the **full** plate
and the dossier's references, then verify both IDs and the mission
reference against the opened form. Cover observed padding for the region
code and mission reference, missing and ambiguous results, and a response
or form belonging to a different mission. For repair-row readback, use
the captured empty and populated shapes to test ID matching and decimal
parsing before testing any persistence.

## MCMA Mode Normal row-write evidence (2026-12-28)

A browser capture (HAR) of an authorized employee adding and editing
repair rows on a real MCMA mission. Only shapes were transcribed; no claim
value was copied. Used by the supervised canary only
(`mcma/portal/mode_normal_row_contracts.py`).

| Observation | Evidence |
|---|---|
| Ajouter (and the edit pencil) first sent `POST /SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/` with `X-Requested-With`, no content type and no body. 200, a JSON list of `{IdRubrique, LibRubrique}` (the 28-entry catalog above). | Manual network capture |
| The checkmark on a new row sent `POST /SinAuto_MCMA/expertise/gestionExpert/createRapportDefDet`, `application/x-www-form-urlencoded; charset=UTF-8`, `X-Requested-With`, with exactly the fields `IdRapportDefDet` (empty), `LibRubrique` (the dropdown label, UTF-8), `IdRubrique`, `MontantHT`, `Taxe`, `MontantTTC`, `TauxVetuste`, `MontantVetuste`, `edit` (empty), `delete` (empty), `IdMission`. Amounts were plain decimals (`999`, `999.99`); vétusté fields were empty or `0`. | Manual network capture |
| Its answer: 200, `text/html; charset=UTF-8`, a JSON object `{"isError": false, "msg": "...", "statut": "success", "IdRapportDefDet": "<new row id>"}`. | Manual network capture |
| The page then reloaded the table: `POST .../listeRapportDefDet` (`IdMission`), and the new `IdRapportDefDet` appeared with four-decimal amounts. | Manual network capture |
| Editing an existing row sent `POST .../updateRapportDefDet` (fields `IdRapportDefDet`, `IdRubrique`, `LibRubrique`, `MontantHT`, `Taxe`, `MontantTTC`, `TauxVetuste`, `MontantVetuste`, `IdMission`); deleting sent `POST .../deleteRapportDefDet` (same fields without `IdMission`). | Manual network capture |

The canary admits only the dropdown read and `createRapportDefDet`, each
bound to the verified mission and the one planned row; update and delete
stay denied. Not yet observed live: what the portal answers for a refused
create, and whether the golden double checkmark click can send a second
create (the canary clicks once, see MODE_NORMAL_GOLDEN_CANARY.md).

---

## Readiness

```
MODE_NORMAL_LIVE_WRITE_READY          = false
GARAGE_CONVENTIONNE_LIVE_WRITE_READY  = false
```

Unchanged, and still correct. The DOM mechanics are now known to work;
the writer is still bound to loopback by
`mcma.portal.writer._require_loopback_host`, and unlocking that is an
INC-23 decision requiring owner approval, not a consequence of this
re-classification.

---

## Original audit (superseded, retained for provenance)

## Evidence levels

| Level | Means |
|---|---|
| `RECOVERED_DOM_EVIDENCE` | The working baseline addressed this selector or function against the live portal. |
| `RECOVERED_NETWORK_EVIDENCE` | The working baseline observed or awaited an actual request/response. |
| `MOCK_INFERRED` | Present only in `mock_server.py` or mock fixtures. **Never observed against SinAuto.** |
| `TARGET_POLICY` | Required by the rebuilt architecture. Says nothing about what SinAuto implements. |
| `UNCONFIRMED` | No sufficient evidence. |

A level is never promoted. Seeing
`page.expect_response(lambda r: "updateDevisDet" in r.url)` proves the old
code *waited for a response whose URL contained that substring*. It does
not prove the full path, the method, the content type, the body keys or
the response schema. Those are separate facts and are classified
separately below.

Baseline commit referenced throughout:
`0290fe9df24c9e2f2b054ee4f8b14b8267f07b12`.

---

## Headline finding

**`createRapportDefDet` — the endpoint the current writer awaits to
persist a Mode Normal row — does not appear anywhere in the baseline.**

```
browser/mode_normal.py         0 occurrences
browser/mode_conventionne.py   0
browser/form_filler.py         0
browser/dom_helpers.py         0
browser/safety_interceptor.py  0
mock_server.py                 6
mcma/portal/writer.py          5
```

The baseline's Mode Normal path clicked the row checkmark and then
re-read the DOM. It never observed a network request for that operation
at all. So the entire Mode Normal persistence contract in the rebuilt
writer — path, method, content type, body fields, response shape — is
**`MOCK_INFERRED`**, and `docs/recovery/PORTAL_CONTRACT.md` §8's own note
that the mock is where the shape came from is consistent with that.

This is the single largest blocker to live Mode Normal writing, and it is
not a detail that can be filled in by reasoning. It has to be observed.

---

## Shared navigation and read

| Fact | Level | Source |
|---|---|---|
| Mission page route `/expertise/frontexpert` | `RECOVERED_DOM_EVIDENCE` | `core/config.py:23`, navigated `mission_navigator.py:30` |
| Search fields `#Matricule`, `#ReferenceCie` | `RECOVERED_DOM_EVIDENCE` | `mission_navigator.py:49,52` |
| Search trigger `a[onclick*='rechercheMission']` | `RECOVERED_DOM_EVIDENCE` | `mission_navigator.py:54` |
| `listeMissions` POST body keys | `MOCK_INFERRED` | mock only; the baseline clicked a control, it did not build the request |
| Claim deep link `/gestionExpert/getSinistre/idSinistre/{id}/rubrique/gestionexpert-index` | `RECOVERED_DOM_EVIDENCE` | `PORTAL_CONTRACT.md` §7, `notifications.py:99` |
| Identity readback selectors | `RECOVERED_DOM_EVIDENCE` | `mission_navigator.py:116-128` |
| Workflow detection selectors | `RECOVERED_DOM_EVIDENCE` | `mode_conventionne.py` table presence checks |

---

## MODE NORMAL

### DOM lifecycle — mostly confirmed

| Fact | Level | Source |
|---|---|---|
| `#VehRepareI` must be checked to reveal the rubriques table | `RECOVERED_DOM_EVIDENCE` | `mode_normal.py:40-44` |
| Add-row control `a.btn-success:has-text('Ajouter'), a:has-text('Ajouter +'), a[onclick*='addRow']` | `RECOVERED_DOM_EVIDENCE` | `mode_normal.py:58` |
| Editable row fields `#IdRubrique`, `#MontantHT`, `#Taxe` | `RECOVERED_DOM_EVIDENCE` | `mode_normal.py:71-74` |
| Row save is the column-7 control | `RECOVERED_DOM_EVIDENCE` | `mode_normal.py:80` |
| Persisted table `#tableRapportDet tbody tr, table.dataTable tbody tr` | `RECOVERED_DOM_EVIDENCE` | `mode_normal.py:105` |
| Temporary-row id semantics (`normal_row_{temp_id}`) | `MOCK_INFERRED` | current writer + mock only; the baseline used first-row/`:has(#MontantHT)` positional selectors instead |

### Persistence — unconfirmed

| Fact | Level |
|---|---|
| An endpoint named `createRapportDefDet` exists | `MOCK_INFERRED` |
| Exact path | `MOCK_INFERRED` |
| HTTP method (POST) | `MOCK_INFERRED` |
| Content type | `MOCK_INFERRED` |
| Request body field names | `MOCK_INFERRED` |
| Success response shape (`{"state": "success"}`) | `MOCK_INFERRED` |
| Failure response shape / reason codes | `MOCK_INFERRED` |

**`MODE_NORMAL_LIVE_WRITE_READY = false`.**

### Native calculation — blocked

The baseline called three functions **defensively**, each guarded by
`typeof … === 'function'` with the failure swallowed
(`dom_helpers.py:122-131`): `CalculerMntArrete`, `CalculerMontantDommage`,
`DevisCalculerMontantCharge`. Guarded calls of that shape are evidence
that the author *hoped* the functions existed, not that they do.

| Fact | Level |
|---|---|
| Function names exist in portal JS | `UNCONFIRMED` (defensive calls only) |
| Which function is the Mode Normal trigger | `UNCONFIRMED` |
| Completion/readiness signal | `UNCONFIRMED` — the baseline used a fixed `wait_for_timeout`, which is not a signal |
| Financial summary readback selectors | `RECOVERED_DOM_EVIDENCE` for the names below; no evidence they are populated by any trigger |

Recovered selector names (`dom_helpers.py:132-139`): `#MontantReparation`,
`#MontantTVA`, `#MontantTTC`, `#TauxVetuste`, `#MontantVetuste`,
`#MontantFranchise`, `#PartResponsabilite`, `#MontantRemise`,
`#MontantChargeSocietaire`, `#MontantChargeMutuelle`.

`PORTAL_ROW_WORKFLOWS.md` §3.1 already records this trigger as
UNCONFIRMED. This audit agrees and adds why.

**`#MontantChargeMutuelle` and `#MontantChargeSocietaire` are READ
evidence only.** The baseline wrote them directly
(`mode_normal.py:127-128`), which `BUSINESS_RULES.md` B.3 classifies as
the prohibited charge-split overwrite. That behaviour is not to be
restored under any evidence level.

---

## GARAGE CONVENTIONNÉ / PEC

### DOM lifecycle — confirmed

| Fact | Level | Source |
|---|---|---|
| Table `#DevisDetTableVal` | `RECOVERED_DOM_EVIDENCE` | `mode_conventionne.py:60` |
| Row edit control (pencil) | `RECOVERED_DOM_EVIDENCE` | `mode_conventionne.py:219-230` |
| `#MontantHTValide`, `#TaxeValide`, `#TauxVetusteValide`, `#MontantVetusteValide` | `RECOVERED_DOM_EVIDENCE` | `mode_conventionne.py:259-266` |
| `#MontantTTCValide` | `RECOVERED_DOM_EVIDENCE` | present in baseline selector set |
| Row save checkmark | `RECOVERED_DOM_EVIDENCE` | `mode_conventionne.py:291-302` |
| Row re-location by label after redraw | `RECOVERED_DOM_EVIDENCE` | `mode_conventionne.py:182-351` |
| `#DevisDetTable`, `#blocDevisValide` | `UNCONFIRMED` | not addressed by the baseline |

### Persistence — partly confirmed, and this is the strongest evidence we have

| Fact | Level | Source |
|---|---|---|
| A response whose URL contains `updateDevisDet` occurs after the row save | `RECOVERED_NETWORK_EVIDENCE` | `mode_conventionne.py:287-288` |
| HTTP status is checked against 200 | `RECOVERED_NETWORK_EVIDENCE` | `mode_conventionne.py:312` |
| Exact full path | `MOCK_INFERRED` |
| Method is POST | `MOCK_INFERRED` — the baseline matched on substring only, never on method |
| Content type | `MOCK_INFERRED` |
| Request body field names | `MOCK_INFERRED` |
| Nonce / row identifier fields | `UNCONFIRMED` |
| Response JSON schema | `MOCK_INFERRED` |

Note the baseline never compared its read-back to the intended values and
returned `True` regardless (`mode_conventionne.py:351`), so it is not
evidence that a write succeeded — only that a response arrived.

### Native calculation

| Fact | Level |
|---|---|
| `DevisCalculerMontantCharge()` is invoked | `RECOVERED_DOM_EVIDENCE` (guarded `typeof` call, `mode_conventionne.py:359-360`) |
| That it exists on the live page | `UNCONFIRMED` |
| Completion signal | `UNCONFIRMED` |
| `#DevisTvaRecupI`, `#DevisMontantChargeMutuelle`, `#DevisMontantChargeSocietaire` | `RECOVERED_DOM_EVIDENCE` |
| `#DevisMontantTVA`, `#DevisMontantTTC`, `#DevisMontantVetusteTotal`, `#DevisMontantFranchise`, `#DevisMontantRemise`, `#DevisPartResponsabilite`, `#MontantArrete`, `#BaseIndemnite` | `RECOVERED_DOM_EVIDENCE` (names appear in `mode_conventionne.py`) |
| That those fields are populated by the trigger | `UNCONFIRMED` |
| Vétusté rate derivation formula | `MOCK_INFERRED` — `writer.py` states this itself |

**`GARAGE_CONVENTIONNE_LIVE_WRITE_READY = false`.**

---

## Header fields

The rebuilt plan writes five non-table fields. Baseline evidence covers
two of them.

| Field | Selector evidence | Note |
|---|---|---|
| `ValeurVenale` | `RECOVERED_DOM_EVIDENCE` | `form_filler.py:33-37`, with a documented fallback to `ValeurVenaleEstime` |
| `ValeurVenaleEstime` | `RECOVERED_DOM_EVIDENCE` | same |
| `Kilometrage` | `UNCONFIRMED` | the baseline filled `#{field_id}` from a caller-supplied dict; no evidence this id exists |
| `NbreJourImmobilisation` | `UNCONFIRMED` | same |
| `PartResponsabilite` | `RECOVERED_DOM_EVIDENCE` as a **calculation input name** (`dom_helpers.py:134`); `UNCONFIRMED` as a writable header field |
| `ObservationMission` | `UNCONFIRMED` | not addressed by the baseline |

The baseline's `fill_main_form` skipped any field that was not present and
carried on (`form_filler.py:39-41`), so its silence is not evidence of
absence — but it is not evidence of presence either.

---

## Final actions — permanently prohibited

Never in any allowlist, at any evidence level:

`#DEVISDET_Btn` · `garageModifierValDevis` · `expertEnregistrerMission` ·
`enregistrerMission` · `#Enregistrer` · Valider · Clôturer/`cloturerMission`
· `expertCloturerMission` · `cloturerTraitement` · GED
`ajouterDocument`/`deleteDocument` · `deleteDevisDet` · `validerDevis`

Enforced by `mcma/portal/final_endpoints.py` and asserted by the safety
suite. The human performs these in their own browser.

---

## What is still needed before any live write

1. **Mode Normal row persistence** — the whole request/response contract.
   No recovered evidence exists at all.
2. **Native calculation trigger** for both workflows — which function,
   and how completion is signalled. Fixed timeouts are not a signal.
3. **Financial summary population** — that the recovered selectors are
   actually filled by that trigger.
4. **`updateDevisDet`** — method, path, content type and body keys, to
   raise it from substring evidence to a contract.
5. **Header field ids** — four of six unconfirmed.

Every one of these is an observation, not a decision. That is what
`tools/capture_sinauto_write_evidence.py` is for.

---

## Readiness

```
MODE_NORMAL_LIVE_WRITE_READY          = false
GARAGE_CONVENTIONNE_LIVE_WRITE_READY  = false
```

This is the expected and correct outcome of C.2. The purpose was to learn
exactly which evidence is missing, not to reach `true`.
