# Supervised Mode Normal golden canary

Owner-approved, supervised canary under RELEASE_GATES.md G5 ("explicit owner
approval before the supervised canary"). It is not general production
automation. It is off by default.

## Scope

| In scope | Never |
|---|---|
| Mode Normal (`mission_normal`) only | PEC / Garage Conventionné |
| MCMA Oujda, MCMA Nador | MAMDA (any scope) |
| Rubriques with a confirmed TVA profile: 1, 2, 3, 7, 8, 12, 16, 28 | Any other rubrique, any NeedsReview plan |
| Visible browser on the paired employee workstation | Headless or server-side execution |
| One canary at a time, globally | Concurrent executions |
| Rows + approved header fields + portal-native calculation, then human review | The agent never sends Enregistrer, Valider, Soumettre, Clôture, GED or any final action |
| After the employee's "Prendre la main": her own field edits, her own rubriques (add, correct, remove) and her own Enregistrer, in the same window | Valider, Soumettre, Clôture, GED (blocked for the pilot, takeover or not) |
| Charge-split fields read only | Writing `MontantChargeMutuelle` / `MontantChargeSocietaire` |

## Architecture decision

A **separate production adapter**, not a relaxation of the generic writer.

- `mcma/portal/writer.py` (`VerifiedMissionWriter`) is unchanged and keeps
  `_require_loopback_host`, `http://`-only URLs and frozen route contracts.
  Every non-canary EXECUTE still uses it with the loopback pilot contracts.
- `mcma/portal/mode_normal_canary.py` is the canary adapter. It reuses, unchanged:
  - the workstation DRY_RUN reader's mission lookup and identity check
    (`mcma/portal/sinauto_mission_read.py`): `open_verified_mission()` (the
    captured four-field search, exactly one candidate matching the full plate
    and both report references, the two-ID open whose exact 302 is verified
    and never followed, the index page), then `verify_form()` on the live page
    once the page's own script has loaded the mission form;
  - `detect_live_workflow` and `require_workflow_agreement` (Mode Normal only).
    The live form (captured 2026-12-28) is decided by its single read-only
    `input#modeReparation` reading `MODE NORMAL` (the same id is also on
    several wrapper `div`s, so only the input counts, and exactly one must
    exist). It must be confirmed by exactly one `table#RapportDetTable`,
    `#MontantReparation`, `#MontantTVA` and `#MontantVetusteTotal`, and by
    no Garage Conventionné blocks (`#DevisDetTable`, `#DevisDetTableVal`,
    `#blocDevisValide`, `#DevisMontantTTC`). `#RapportDetTable` alone
    decides nothing: the Garage Conventionné form has it too. Anything else
    ends `IDENTITY_FAILED` before any save, with `WORKFLOW_NOT_MODE_NORMAL`
    or `WORKFLOW_INDETERMINATE_<code>`. (The fourth live run stopped here:
    the old detector expected the mock's `#tableRapportDet`.
    `detect_observed_workflow` still serves the loopback-only generic writer
    against that mock.)
  - the golden `ModeNormalLiveDriver` primitives from `9a2c57c`, in golden order
    (`#VehRepareI` → Ajouter → `#IdRubrique`/`#MontantHT`/`#Taxe` → column-7
    checkmark), with every primitive's result checked. The checkmark is
    clicked once: the column click, and the golden JS click only if no create
    was sent within 2 s (the golden code always did both, which could send a
    second create);
  - the golden calculation functions.
- Row persistence follows the live capture of 2026-12-28
  (`mcma/portal/mode_normal_row_contracts.py`, LIVE_WRITE_EVIDENCE_MATRIX.md):
  - the repair table must be empty before the first row
    (`REPAIR_TABLE_NOT_EMPTY`); the canary never edits or deletes a row;
  - each row's one `createRapportDefDet` must carry the verified `IdMission`,
    an empty `IdRapportDefDet`, the planned `IdRubrique` with the portal's own
    dropdown label, and exactly the planned `MontantHT`, `Taxe` and
    `MontantTTC` = HT + Taxe, with no vétusté. Anything else is never sent;
  - its answer must be `isError: false`, `statut: "success"` with a new
    `IdRapportDefDet` (`READBACK_ROW_CREATE_REJECTED` /
    `READBACK_ROW_CREATE_RESPONSE_UNREADABLE` otherwise);
  - the reloaded `listeRapportDefDet` must then hold exactly that row id for
    that rubrique with the planned amounts (`READBACK_ROW_ID_MISMATCH`,
    `READBACK_SAVED_ROW_MISMATCH`), every earlier row unchanged.
- Saved rows are reconciled by `IdRubrique` and row id from the mission's own
  `listeRapportDefDet` read, never by a rendered label. The final check
  requires exactly the rows this run created (`FINAL_ROW_ID_MISMATCH`),
  compares the saved HT, Taxe and TTC sums with the plan, then the portal's
  own summary (twice). As captured, the page's `ChangeTvaRecup()` writes the
  table totals after every save: Taxe to `#MontantTVA`, MontantTTC to
  `#MontantReparation`. `#MontantTTC` is only the editing row's disabled
  input, so it is never read as the summary.
- Header fields from the plan, each filled then read back exactly:
  | SinAuto field | Form name | Wexia source |
  |---|---|---|
  | Ref. Dossier | `ReferenceDossier__S` | `dossier.reference_number` (Wexia reference, trimmed; omitted when missing or blank -- never `claim_number`) |
  | Date MEC | `DateMECVeh__DA` | `vehicule.first_registration_date`, else `dossier.first_registration_date` |
  | Date Devis | `DateDevis__DA` | `extracted_data.date_devis` of the quote linked to the selected estimate or its parents (`source_quote_id`), if that quote is not archived |
  | Date Validation devis | `DateValDevis__DA` | `approved_at` of that quote's approved quote estimate, converted to `Africa/Casablanca` before taking the calendar date (rules from the locked `tzdata` package; a timestamp without an offset writes nothing) |
  | Kilométrage | `Kilometrage__I` | `vehicule.mileage_km`, else `dossier.mileage_km` (unchanged) |
  | Nbre jour Immobilisation | `NbreJourImmobilisation__I` | selected estimate's `estimated_days`, only when > 0 (unchanged) |

  Dates are written `DD/MM/YYYY`; date-only Wexia fields are kept exactly
  as exported, never shifted. The four new fields are Mode Normal only;
  each must be a single enabled, editable text input of `#formExpertMission`
  with its captured name, checked before the first row is saved
  (`FIELD_NOT_EDITABLE` otherwise). A missing or unlinked source writes
  nothing. Date RDV and Date Fin Travaux have no Wexia source and are left
  to the employee. Live, `DateMECVeh` carries SinAuto's
  `$('.input-mask-date').mask('99/99/9999')` (jquery.maskedinput 1.4.1);
  the isolated Chromium test runs that same library.
- PartResponsabilite: on the live form it is a select of 0 % / 50 % / 100 %
  that SinAuto renders disabled. It is read after the identity and
  workflow checks, before the first click of the fill (even `#VehRepareI`):
  - locked and equal to the dossier plan's value, or not in the plan: kept
    as it is (never selected or typed), re-checked unchanged before the
    charge recalculation (`PART_RESPONSABILITE_CHANGED`);
  - locked at another value: the run stops before any save with
    `PART_RESPONSABILITE_LOCKED_<SinAuto>_PLAN_<dossier>` (six closed
    results). Central records it as `IDENTITY_FAILED` with that
    `reason_code` (the dispatch row keeps `IDENTITY_FAILED`), and the run
    screen shows the employee both values;
  - editable: filled from the plan with the other header fields;
  - missing, duplicated, not a select or not one of the three options:
    `IDENTITY_FAILED` / `PART_RESPONSABILITE_UNREADABLE`, before any save.
- Montant à charge mutuelle / sociétaire: after the last saved row has
  reloaded and the header fields are set, the runner calls SinAuto's own
  `ChangeTvaRecup()` (which refreshes the summary and calls
  `CalculerMontantCharge()`), then reads `#MontantChargeMutuelle` and
  `#MontantChargeSocietaire` twice. SinAuto alone computes and writes them,
  from the mission's responsibility share (a disabled select), TVA
  récupérable, vétusté and remise. The runner never writes either field and
  never re-derives the split. It requires that both reads agree
  (`CHARGE_SPLIT_UNSTABLE`), that the base is the verified TTC
  (`CHARGE_SPLIT_BASE_MISMATCH`), and SinAuto's own identity: mutuelle =
  TTC − sociétaire − remise, or mutuelle = 0 when sociétaire + remise cover
  the repair (`CHARGE_SPLIT_INCONSISTENT`; at 100 % responsibility,
  Charge mutuelle = 0 is correct). A missing or failing recalculation
  stops the run (`CHARGE_RECALC_MISSING`, `CHARGE_RECALC_FAILED`). The
  values never enter the evidence.
- `mcma/portal/canary_network.py` is the canary-only network policy:
  - The production entry point takes no host; it is pinned to
    `https://sinauto.mamda-mcma.ma`. (The isolated browser test alone reaches
    the run with an explicit loopback host.)
  - The guard is the DRY_RUN reader's: every admitted request is fetched by the
    guard with `max_redirects=0`, never continued, so no redirect hop is ever
    followed unchecked.
  - The search landing page is fetched but given to the browser as an inert
    placeholder: its own scripts, images and background requests (mission
    lists, notifications, GED) never run, so the agent's exact four-field
    search is the only search sent. The verified mission index is the real
    page, with its scripts. (First live run: the real landing page's
    background requests stopped the canary in SEARCH, before any write.)
  - While the verified index initializes (index loaded, mission not yet
    entered), exactly three of its own background requests are denied and
    recorded but not fatal: `POST .../gestionExpert/listeMissionExpert`,
    `GET .../notification/ged` and `GET .../notification/alerte`, as
    non-navigation XHR/fetch only. They are never sent, in any phase, and are
    fatal anywhere else (before the index, after the mission is entered,
    inside a row window). Every other unexpected request stays fatal. (Second
    live run: these three stopped the canary at the index, before any write.)
  - From the verified index on, the visible browser's own favicon fetch of the
    mission page -- exactly `GET /SinAuto_MCMA/public/images/logo-mcma.ico`,
    resource type `other`, no query, no body -- is denied (never sent) and
    recorded as `FAVICON_DENIED`, but not fatal, in every later phase. Any
    other path or shape, or the same request before the index, stays fatal.
    (Third live run, 2026-12-28: this favicon aborted mission setup after
    search and `getMission` succeeded, before any save. Headless Chromium never
    requests favicons, which is why the earlier rehearsal missed it.)
  - The page's own `getMission` load must be admitted and answered 200
    (otherwise `IDENTITY_FAILED` / `FORM_LOAD_NOT_OBSERVED`), and the form it
    produced must pass the identity and Mode Normal workflow checks before any
    fill.
  - Final endpoints, any path naming a final action (`enregistrer`,
    `valider`, `soumettre`, `cloturer`, a `ged` segment) and charge-split paths
    are denied at every moment of the agent's run. Valider, Soumettre,
    Clôturer and GED stay blocked even after a takeover. The one exception
    is the employee's own Enregistrer after "Prendre la main" (below).
  - Before writing, only the DRY_RUN lookup steps, the mission page's own reads
    for the one authorized mission (the empty-body `getMission` form load and
    `listeRapportDefDet` with that `IdMission`) and same-host static
    `script`/`stylesheet`/`image`/`font` GETs are allowed.
  - Just before a row's Ajouter click the row is armed: one captured rubrique
    dropdown read (`POST /SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/`,
    no body) is allowed.
  - The row window opens immediately before the checkmark click and closes
    right after exact read-back. It allows exactly one `createRapportDefDet`
    bound as above, within 20 s; any other request in it is a violation.
  - Native calculation gets no window.
  - Any unexpected request, popup, websocket, sub-frame, cross-origin or
    navigation request is a violation, and the run ends in `WRITE_ABORTED`.
- `mcma/planning/canary.py` holds the one plan-eligibility rule. The API
  (creation), the dispatcher (start) and the runner (before the browser opens)
  all apply the same rule.

## The opt-in (server-owned)

`Settings.mode_normal_golden_canary_enabled`, default `false`. Only the central
server reads it, and only at startup. It cannot be set from a request, from the
frontend or from a runner. The runner only follows the `execution_profile` the
server puts on an EXECUTE claim envelope.

### Enable (before the supervised test)

Docker deployment:

1. Add `MCMA_MODE_NORMAL_GOLDEN_CANARY_ENABLED=true` to the env file the
   compose service uses.
2. Restart the service: `docker compose up -d` with the same env file.

Native deployment:

1. Add `mode_normal_golden_canary_enabled = true` to `/etc/mcma/mcma.toml`.
2. Restart the service.

Either way, confirm the log line
`SUPERVISED MODE NORMAL GOLDEN CANARY IS ENABLED` at startup.

### Disable (immediately after)

1. Remove the line, or set it to `false`.
2. Restart the service.
3. Confirm the warning line is gone, and that `POST /jobs/{id}/executions`
   returns `503 RUNNER_CONTROL_PLANE_UNAVAILABLE` again.

Disable only once the canary job is terminal. A job left RUNNING across a
restart with the canary off cannot finish. It then lands on
`INTERRUPTED_NEEDS_HUMAN_REVIEW` when its lease expires, which is fail-closed.

## Preconditions (each enforced in code)

- **Plan:** the workflow is exactly `MODE_NORMAL`. There is no NeedsReview, the
  plan is writeable, and every rubrique is in {1, 2, 3, 7, 8, 12, 16, 28}. This
  is checked by the API, the dispatcher, the runner and the adapter. The
  adapter also refuses a planned non-zero vétusté (the golden sequence types
  none) and an identity without both report references.
- **Account:** the account is `acct-mcma-oujda` or `acct-mcma-nador`, MCMA and
  active. The employee has access to it, and the paired runner belongs to that
  employee and reports a READY session.
- **Parent:** the parent DRY_RUN is `DRY_RUN_VERIFIED`. The canary repeats the
  same lookup and identity check itself, then re-verifies the live form and the
  workflow before every row and before the calculation.
- **One at a time:** no other EXECUTE dispatch is CLAIMED or RUNNING. This is
  checked inside the claim transaction and re-checked at start.
- **Lease:** the execution lease is valid before and after every row mutation.

## Prendre la main (employee takeover)

- The workstation runner shows a **Prendre la main** button. It is enabled
  only once central has confirmed `READY_FOR_HUMAN_REVIEW` for the run (the
  runner arms it when the job worker's `on_ready_for_review` returns, which
  happens only on that confirmation). Before that, during the fill, and for
  any failed, aborted, cancelled or locked-responsibility run, it stays
  disabled and a click is refused.
- On click (one way for the run): the canary's network policy moves from
  `REVIEW` to `MANUAL` and the agent stops acting in the window -- no read,
  no click, no evaluation, until the window closes. The page is left exactly
  as it is.
- In `MANUAL` the window admits only:
  - same-host static GETs and the page's own reloads for this mission
    (`getMission`, `listeRapportDefDet`);
  - her own rubriques, in the shapes captured live (ma4, 2026-12-28), each
    main-frame XHR, POST, `X-Requested-With`, urlencoded, no query, every
    field name once:
    - the rubrique dropdown read (`listeRubriqueFactureDet`), as often as
      she opens it (`HUMAN_RUBRIQUE_LIST_READ`);
    - `createRapportDefDet` (`HUMAN_ROW_CREATE`): the eleven captured
      fields, `IdMission` equal to the verified mission, an empty
      `IdRapportDefDet`, empty `edit`/`delete`;
    - `updateRapportDefDet` (`HUMAN_ROW_UPDATE`): the nine captured fields,
      `IdMission` equal to the verified mission, and an `IdRapportDefDet`
      this mission's table holds;
    - `deleteRapportDefDet` (`HUMAN_ROW_DELETE`): the eight captured fields
      (no `IdMission` -- as captured), and an `IdRapportDefDet` this
      mission's table holds.
    "This mission's table" is the row ids of the last `listeRapportDefDet`
    reload for the verified mission answered with 200 and the captured
    shape (the guard reads that answer in memory; ids are never put in
    evidence), plus rows her own creates were answered with. Any other
    answer forgets every row. Her rubriques and amounts are SinAuto's to
    check, not the agent's.
  - the employee's Enregistrer (`HUMAN_SAVE`): SinAuto's own
    `EnregistrerMission()` post to
    `/SinAuto_MCMA/expertise/gestionExpert/expertEnregistrerMission` --
    main-frame XHR, POST, `X-Requested-With`, urlencoded, no query, only
    the named controls of the captured `#formExpertMission`, each once, with
    `IdMission__I` and `IdSinistre__I` equal to the verified mission.
- Everything else stays denied: Valider, Soumettre, Clôturer, GED, other
  missions, rows of another table, charge-split paths, navigation. The
  agent itself never updates or deletes a row, in any phase.
  SinAuto's own locked fields stay locked (the locked PartResponsabilite
  select has no `name`, so Enregistrer never sends it).
- `expertEnregistrerMission` stays on the permanent final-endpoint list: the
  agent can never send it. Only the `MANUAL` branch, entered by the
  employee's click, admits her request.
- The runner log records `human_takeover_available`, `_requested`,
  `_started`, `_ended` (or `_refused`); the evidence file carries
  `"takeover": "MANUAL"` and the employee's requests as `MANUAL` records.
- Closing the window leads to the existing confirmation in the application,
  unchanged.
- **Live Enregistrer evidence (2026-12-31):** the save included the
  `DateFinTravaux__DA` field, even when empty. SinAuto returned HTTP 200 with
  `state: success`, then reloaded the same mission form and its saved rows.
  The row create, update and delete rules are from the live capture; what
  the live page sends after a delete (ma4 shows two deletes and no table
  reload) is not known -- any request other than those listed is denied.

## Outcomes

| Outcome | Meaning | Employee action |
|---|---|---|
| `READY_FOR_HUMAN_REVIEW` | Every row created once, confirmed by the portal and read back exactly under its returned row id. Header fields read back. Native calculation ran. Two independent summary reads reconcile TVA and TTC with the plan. The SinAuto window stays open. | Review the window. To edit or save, click **Prendre la main** in the runner, then edit fields or rubriques and click Enregistrer in the same window. Valider / Soumettre / Clôturer / GED stay blocked. Close the window, then confirm in the application. |
| `WRITE_ABORTED` | Any mismatch, violation, cancellation, lease loss or browser close. | If anything was typed, the browser stays open (all network blocked) for up to 30 min. Inspect what was written and correct it manually. |
| `IDENTITY_FAILED` | No single fully matching mission, a form that disagrees, or a workflow other than Mode Normal -- before any mutation. | None. Nothing was written. |

## Evidence

The runner writes one JSON file per run to
`%LOCALAPPDATA%\MCMA Runner\canary_evidence\`. It contains:

- the outcome, a fixed reason code and the number of rows written;
- one record per request: phase, row index, method, normalized path (numeric
  and opaque identifier segments replaced, query dropped), resource type, decision, reason, relative
  time, HTTP status, and body field NAMES plus a hash of those names.

It never contains values, cookies, credentials, claimant data or raw bodies.
`ROW_CREATE` records show each create's status and body field names (never
its values or the returned row id).
