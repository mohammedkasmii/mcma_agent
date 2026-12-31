"""Real Chromium, real Playwright routing, the REAL golden driver: the
supervised Mode Normal canary fills a complete mission against a loopback
fixture portal, and a wrong or ambiguous mission causes zero writes.

Two plain HTTP servers run on loopback for each test:

  * the PORTAL replays the captured MCMA flow (search page, four-field
    search, two-ID open with its 302 and selection cookie, index) and
    serves a working mission page: its own script loads the form
    (getMission) and the saved rows (listeRapportDefDet); Ajouter reads
    the rubrique dropdown (listeRubriqueFactureDet) and adds an editing
    row; the 7th-column checkmark posts createRapportDefDet with the eleven
    captured fields, the portal answers in the captured shape with the new
    IdRapportDefDet, and the page reloads the table; the four golden
    calculation functions exist. Every create the portal receives is a
    WRITE and is counted, and every request it receives is checked against
    the allowlist -- no final action may ever arrive;
  * the TRAP is a foreign destination; it must receive zero requests.

The canary runs through _run_canary with the portal's loopback host (the
reviewed loopback rule of sinauto_allowed_host); the production entry
point takes no host and always targets the real portal. The browser is
requested VISIBLE (headless=False) exactly as in production; under the
isolation runner it is shown on a virtual display.

Marked like every other real-browser test: it runs only inside the
verified loopback-only isolation (ci/run_tests_in_netns.sh) and is
deselected locally by -m "not egress_proof". All data is synthetic."""

from __future__ import annotations

import asyncio
import contextvars
import html
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import pytest

from mcma.app.workstation_runner.takeover import HumanTakeoverGate, TakeoverState, run_with_takeover
from mcma.core.money import Money
from mcma.domain.enums import FormFieldSelector, RepairWorkflow
from mcma.domain.values import (
    ClaimReference,
    FormFieldIntent,
    IdSinistre,
    MissionReference,
    RegistrationPlate,
    RubriqueId,
)
from mcma.portal.browser import launch_browser
from mcma.portal.canary_network import MISSION_FORM_FIELD_NAMES
from mcma.portal.identity import ExpectedIdentity
from mcma.portal.mode_normal_canary import _run_canary
from mcma.portal.mode_normal_live import ModeNormalLiveDriver
from mcma.portal.writer import PortalRowIntent, WriterPlanData, require_mcma_writer_account

pytestmark = [pytest.mark.egress_proof, pytest.mark.requires_egress_isolation]

BASE = "/SinAuto_MCMA/expertise"
SEARCH_PAGE = f"{BASE}/frontexpert"
SEARCH = f"{BASE}/FrontExpert/listeMissions"
INDEX = f"{BASE}/gestionExpert/index"
ROWS = f"{BASE}/gestionExpert/listeRapportDefDet"
SAVE = f"{BASE}/gestionExpert/createRapportDefDet"
UPDATE = f"{BASE}/gestionExpert/updateRapportDefDet"
DELETE = f"{BASE}/gestionExpert/deleteRapportDefDet"
DROPDOWN = "/SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/"
FAVICON = "/SinAuto_MCMA/public/images/logo-mcma.ico"
ENREGISTRER = f"{BASE}/gestionExpert/expertEnregistrerMission"
CLOTURER = f"{BASE}/gestionExpert/expertCloturerMission"
# The portal's dropdown labels as captured (fixture copy, a subset).
LABELS = {
    "1": "FOURNITURES CARROSSERIE (ORIGINES)", "2": "FOURNITURES CARROSSERIE (ADAPTABLES) ",
    "3": "FOURNITURES CARROSSERIE (R\u00c9CUP\u00c9RABLES)", "7": "MAIN D'OEUVRE CARROSSERIE ",
    "8": "MAIN D''OEUVRE M\u00c9CANIQUE", "12": "MAIN D''OEUVRE PEINTURE ", "16": "PEINTURES ET INGR\u00c9DIENTS",
}
CREATE_FIELDS = ["IdRapportDefDet", "LibRubrique", "IdRubrique", "MontantHT", "Taxe", "MontantTTC",
                 "TauxVetuste", "MontantVetuste", "edit", "delete", "IdMission"]
# The captured (ma4) row edit and removal, in their order; the delete carries no IdMission.
UPDATE_FIELDS = ["IdRapportDefDet", "IdRubrique", "LibRubrique", "MontantHT", "Taxe", "MontantTTC",
                 "TauxVetuste", "MontantVetuste", "IdMission"]
DELETE_FIELDS = UPDATE_FIELDS[:-1]
SCRIPT = "/SinAuto_MCMA/js/gestionExpert.js"
# SinAuto's own jQuery and date-mask plugin, as the live index loads them (vendor/README.md);
# the live mission fragment's FormElements.init() runs $('.input-mask-date').mask('99/99/9999').
JQUERY = "/SinAuto_MCMA/public/plugins/jquery/jquery.min.js"
MASKEDINPUT = "/SinAuto_MCMA/public/plugins/maskedinput/jquery.maskedinput.min.js"
_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
VENDOR_SCRIPTS = {
    JQUERY: open(os.path.join(_VENDOR, "jquery-2.1.3.min.js"), encoding="utf-8").read(),
    MASKEDINPUT: open(os.path.join(_VENDOR, "jquery.maskedinput-1.4.1.min.js"), encoding="utf-8").read(),
}
# What the real search landing page loads and sends on its own (seen live:
# the canary stopped in SEARCH on these). Served inert, the browser must
# never request any of them.
SEARCH_PAGE_SCRIPT = "/SinAuto_MCMA/js/frontExpert.js"
SEARCH_PAGE_IMAGE = "/SinAuto_MCMA/images/logo.png"
# What the live mission index sends on its own while it initializes, before
# its getMission form load (seen live 2026-12-25). Always blocked; tolerated
# (not fatal) only during that initialization.
INDEX_BACKGROUND = (("POST", f"{BASE}/gestionExpert/listeMissionExpert"), ("GET", f"{BASE}/notification/ged"),
                    ("GET", f"{BASE}/notification/alerte"))
BACKGROUND = (SEARCH, f"{BASE}/FrontExpert/listeMissionExpert", f"{BASE}/notification/alerte",
              f"{BASE}/ged/listeDocuments", "/SinAuto_MCMA/images/alerte.png")
ID_SINISTRE, ID_MISSION = "4810275", "5193346"
OPEN = f"{BASE}/gestionExpert/getSinistre/idSinistre/{ID_SINISTRE}/idMission/{ID_MISSION}/rubrique/gestionExpert-index"
FORM = f"{BASE}/gestionExpert/getMission/idMission/{ID_MISSION}"
DOSSIER_PLATE, PORTAL_PLATE = "11111-A-1", "11111-A-01"
MISSION_REF, CLAIM_REF = "MCMTEST00001", "SIN-TEST-0001"
# The supervised test's plan (synthetic values): 2,380.00 HT + 476.00 TVA = 2,856.00 TTC.
PLAN = [("2", "1000.00", "200.00"), ("7", "900.00", "180.00"), ("12", "480.00", "96.00")]


def _row(**overrides) -> dict:
    row = {"IdSinistre": ID_SINISTRE, "IdMission": ID_MISSION, "ReferenceCie": CLAIM_REF,
           "ReferenceMission": MISSION_REF + "   ", "Matricule": PORTAL_PLATE}
    row.update(overrides)
    return row


DECOYS = [_row(IdSinistre="4810001", IdMission="5190001", ReferenceCie="SIN-TEST-0777",
               ReferenceMission="MCMTEST00777", Matricule="11111-B-01")]

PAGE_JS = r"""
(function () {
  var M = null;  // read once the body exists (this script runs in <head>)
  var G = '/SinAuto_MCMA/expertise/gestionExpert/';
  var DATA = [];
  function xhr(method, url, body, done) {
    var x = new XMLHttpRequest();
    x.open(method, url, true);
    x.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
    if (body !== null) x.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=UTF-8');
    x.onload = function () { done(x.status, x.responseText); };
    x.send(body);
  }
  function render() {
    var tb = document.querySelector('#RapportDetTable tbody');
    tb.innerHTML = '';
    DATA.forEach(function (r) {
      var tr = document.createElement('tr');
      tr.setAttribute('data-rubrique', r.IdRubrique);
      [r.LibRubrique, r.MontantHT, r.Taxe, r.MontantTTC, r.TauxVetuste, r.MontantVetuste, ''].forEach(function (v) {
        var td = document.createElement('td'); td.textContent = v; tr.appendChild(td);
      });
      // Modifier / Supprimer, as the employee uses them (icons: no text).
      var actions = document.createElement('td');
      actions.innerHTML = '<a href="#" class="edit" style="display:inline-block;width:12px;height:12px"></a>' +
        '<a href="#" class="delete" style="display:inline-block;width:12px;height:12px"></a>';
      actions.querySelector('a.edit').addEventListener('click', function (e) { e.preventDefault(); editRow(tr, r); });
      actions.querySelector('a.delete').addEventListener('click', function (e) { e.preventDefault(); deleteRow(r); });
      tr.appendChild(actions);
      tb.appendChild(tr);
    });
  }
  function form(fields) {
    return fields.map(function (f) { return f[0] + '=' + encodeURIComponent(f[1]); }).join('&');
  }
  function rowFields(tr) {
    var rub = tr.querySelector('#IdRubrique');
    return {rub: rub, label: rub.options[rub.selectedIndex] ? rub.options[rub.selectedIndex].text : '',
            ht: tr.querySelector('#MontantHT').value, taxe: tr.querySelector('#Taxe').value,
            ttc: tr.querySelector('#MontantTTC').value, taux: tr.querySelector('#TauxVetuste').value,
            vet: tr.querySelector('#MontantVetuste').value};
  }
  function updateRow(tr, r) {
    // The captured updateRapportDefDet: nine fields, the row's own id, IdMission.
    var f = rowFields(tr);
    var body = form([['IdRapportDefDet', r.IdRapportDefDet], ['IdRubrique', f.rub.value], ['LibRubrique', f.label],
                     ['MontantHT', f.ht], ['Taxe', f.taxe], ['MontantTTC', f.ttc], ['TauxVetuste', f.taux],
                     ['MontantVetuste', f.vet], ['IdMission', M]]);
    xhr('POST', G + 'updateRapportDefDet', body, function (s, t) {
      if (s === 200 && JSON.parse(t).statut === 'success') loadTable(changeTvaRecup);
    });
  }
  function deleteRow(r) {
    // The captured deleteRapportDefDet: eight fields, no IdMission.
    var body = form([['IdRapportDefDet', r.IdRapportDefDet], ['IdRubrique', r.IdRubrique],
                     ['LibRubrique', r.LibRubrique], ['MontantHT', r.MontantHT], ['Taxe', r.Taxe],
                     ['MontantTTC', r.MontantTTC], ['TauxVetuste', r.TauxVetuste],
                     ['MontantVetuste', r.MontantVetuste]]);
    xhr('POST', G + 'deleteRapportDefDet', body, function (s, t) {
      if (s === 200 && JSON.parse(t).statut === 'success') loadTable(changeTvaRecup);
    });
  }
  function editingRow(tr, r, onSave) {
    // Ajouter or Modifier: the editing row's dropdown is read from the portal first.
    xhr('POST', '/SinAuto_MCMA/gestion/reparation/listeRubriqueFactureDet/', null, function (s, t) {
      if (s !== 200) return;
      var opts = '<option value=""></option>';
      JSON.parse(t).forEach(function (o) {
        var opt = document.createElement('option'); opt.value = o.IdRubrique; opt.textContent = o.LibRubrique;
        if (r && r.IdRubrique === o.IdRubrique) opt.setAttribute('selected', 'selected');
        opts += opt.outerHTML;
      });
      var v = function (k) { return r ? String(r[k]).replace(/"/g, '') : ''; };
      tr.innerHTML = '<td><select id="IdRubrique">' + opts + '</select></td>' +
        '<td><input id="MontantHT" value="' + v('MontantHT') + '"></td>' +
        '<td><input id="Taxe" value="' + v('Taxe') + '"></td><td><input id="MontantTTC" value="' + v('MontantTTC') + '"></td>' +
        '<td><input id="TauxVetuste" value="' + v('TauxVetuste') + '"></td>' +
        '<td><input id="MontantVetuste" value="' + v('MontantVetuste') + '"></td><td><a href="#" class="save">OK</a></td>';
      tr.querySelector('a.save').addEventListener('click', function (e) { e.preventDefault(); onSave(tr); });
      // the live onBeginEdit
      tr.querySelector('#MontantHT').addEventListener('keyup', function () { window.CalculerMontantTTC(); });
      tr.querySelector('#Taxe').addEventListener('keyup', function () { window.CalculerMontantTTC(); });
      tr.querySelector('#MontantTTC').disabled = true;
      if (!tr.parentNode) {
        var tb = document.querySelector('#RapportDetTable tbody');
        tb.insertBefore(tr, tb.firstChild);
      }
    });
  }
  function editRow(tr, r) {
    if (document.getElementById('MontantHT')) return;
    editingRow(tr, r, function (row) { updateRow(row, r); });
  }
  function loadTable(then) {
    xhr('POST', G + 'listeRapportDefDet', 'IdMission=' + encodeURIComponent(M), function (s, t) {
      if (s === 200) { DATA = JSON.parse(t).aaData; render(); if (then) then(); }
    });
  }
  function num(v) { return parseFloat(v === null || v === undefined || v === '' ? 0 : v); }
  function totaux() {
    var t = {Taxe: 0, MontantTTC: 0, MontantVetuste: 0};
    DATA.forEach(function (r) { for (var f in t) t[f] = t[f] + num(r[f]); });
    return t;
  }
  // The live summary: the table totals' Taxe and MontantTTC, as numbers,
  // then the charge split.
  function changeTvaRecup() {
    var t = totaux(), bias = num(document.getElementById('MontantReparation').getAttribute('data-bias'));
    document.getElementById('MontantVetusteTotal').value = t.MontantVetuste;
    document.getElementById('MontantTVA').value = t.Taxe;
    document.getElementById('MontantReparation').value = t.MontantTTC + bias;
    window.CalculerMontantCharge();
  }
  window.ChangeTvaRecup = changeTvaRecup;
  // The index's isNull, as captured.
  window.isNull = function (valeur, replace) {
    if (valeur == null || valeur == 0 || isNaN(valeur)) { return replace; }
    return valeur;
  };
  function val(id) { var el = document.getElementById(id); return el ? el.value : null; }
  function checked(id) { var el = document.getElementById(id); return !!(el && el.checked); }
  function setNative(id, value) {
    // Records what SinAuto's own function wrote, so the test can prove nothing else wrote it.
    var el = document.getElementById(id); el.value = value; el.setAttribute('data-native', el.value);
  }
  function saveRow(tr) {
    // The captured createRapportDefDet: eleven fields, IdRapportDefDet empty.
    var rub = tr.querySelector('#IdRubrique');
    if (!rub) return;
    // As live: MontantTTC is the editing row's disabled input, which the
    // page's own CalculerMontantTTC() fills on keyup.
    var ht = tr.querySelector('#MontantHT').value, taxe = tr.querySelector('#Taxe').value;
    var ttc = tr.querySelector('#MontantTTC').value;
    var label = rub.options[rub.selectedIndex] ? rub.options[rub.selectedIndex].text : '';
    var fields = [['IdRapportDefDet', ''], ['LibRubrique', label], ['IdRubrique', rub.value], ['MontantHT', ht],
                  ['Taxe', taxe], ['MontantTTC', ttc], ['TauxVetuste', tr.querySelector('#TauxVetuste').value],
                  ['MontantVetuste', tr.querySelector('#MontantVetuste').value],
                  ['edit', ''], ['delete', ''], ['IdMission', M]];
    var body = fields.map(function (f) { return f[0] + '=' + encodeURIComponent(f[1]); }).join('&');
    tr.innerHTML = '<td>...</td><td></td><td></td><td></td><td></td><td></td><td></td>';
    xhr('POST', G + 'createRapportDefDet', body, function (s, t) {
      // As live: onSave reloads the table, onAfterSave runs ChangeTvaRecup().
      if (s === 200 && JSON.parse(t).statut === 'success') loadTable(changeTvaRecup);
    });
  }
  function addRow() {
    if (document.getElementById('MontantHT')) return;
    editingRow(document.createElement('tr'), null, saveRow);
  }
  window.CalculerMontantDommage = function () {};
  window.CalculerMntArrete = function () {};
  window.CalculerMontantVetuste = function () {};
  // CalculerMontantCharge as captured 2026-12-28 (this mission's template
  // constants: TauxFranchise/FranchiseMin/FranchiseMax '.0000', the '1' == 1
  // branch), with jQuery's .val()/.is(':checked') written as plain DOM.
  window.CalculerMontantCharge = function () {
    if (document.getElementById('MontantChargeMutuelle').getAttribute('data-mode') === 'stale') return;
    var MontantReparation = parseFloat(isNull(val('MontantReparation'), 0));
    var MontantTVA = parseFloat(isNull(val('MontantTVA'), 0));
    var MontantVetuste = parseFloat(isNull(val('MontantVetusteTotal'), 0));
    var MontantFranchise = parseFloat(isNull(val('MontantFranchise'), 0));
    var PartResponsabilite = parseFloat(isNull(val('PartResponsabilite'), 0));
    var MontantRemise = parseFloat(isNull(val('MontantRemise'), 0));
    var TauxFranchise = parseFloat(isNull('.0000', 0));
    var FranchiseMin = parseFloat(isNull('.0000', 0));
    var FranchiseMax = parseFloat(isNull('.0000', 0));
    if (FranchiseMax == 0) { FranchiseMax = 1000000000000000; }
    var MontantChargeSocietaire, MontantArrete, CalcMTFranchise;
    if (checked('TvaRecupI')) {
      CalcMTFranchise = ((MontantReparation - MontantVetuste - MontantRemise - MontantTVA) * TauxFranchise) / 100;
      MontantFranchise = CalcMTFranchise;
    } else {
      CalcMTFranchise = ((MontantReparation - MontantVetuste - MontantRemise) * TauxFranchise) / 100;
      MontantFranchise = CalcMTFranchise;
    }
    if (CalcMTFranchise < FranchiseMin) {
      document.getElementById('MontantFranchise').value = FranchiseMin; MontantFranchise = FranchiseMin;
    } else if (CalcMTFranchise > FranchiseMax) {
      document.getElementById('MontantFranchise').value = FranchiseMax; MontantFranchise = FranchiseMax;
    } else if (CalcMTFranchise != 0) {
      document.getElementById('MontantFranchise').value = CalcMTFranchise;
    }
    if (checked('TvaRecupI')) { MontantArrete = MontantReparation - MontantVetuste - MontantTVA; }
    else { MontantArrete = MontantReparation - MontantVetuste; }
    if ('1' == 1) {
      MontantChargeSocietaire = (MontantArrete * PartResponsabilite / 100) + MontantVetuste;
    } else {
      if (PartResponsabilite == 0) { PartResponsabilite = 100; }
      MontantChargeSocietaire = (MontantFranchise * PartResponsabilite / 100) + (MontantVetuste);
    }
    if (checked('TvaRecupI')) { MontantChargeSocietaire = MontantChargeSocietaire + MontantTVA; }
    var MontantChargeMutuelle = MontantReparation - MontantChargeSocietaire - MontantRemise;
    if (MontantChargeSocietaire < 0) { MontantChargeSocietaire = 0; }
    if (MontantChargeMutuelle < 0) { MontantChargeMutuelle = 0; }
    setNative('MontantChargeSocietaire', MontantChargeSocietaire);
    setNative('MontantChargeMutuelle', MontantChargeMutuelle);
  };
  // The live definition: the editing row only (a no-op once it is saved).
  window.CalculerMontantTTC = function () {
    var ttc = document.getElementById('MontantTTC');
    if (!ttc) return;
    ttc.value = num(document.getElementById('MontantHT').value) + num(document.getElementById('Taxe').value);
  };
  function background(then) {
    // The live index's own initialization requests, all settled (answered
    // or blocked) before the form is loaded.
    if (document.body.getAttribute('data-background') !== '1') { then(); return; }
    var pending = 3;
    function settled() { if (--pending === 0) then(); }
    function send(method, url, body, useFetch) {
      if (useFetch) {
        fetch(url, {headers: {'X-Requested-With': 'XMLHttpRequest'}}).then(settled, settled);
        return;
      }
      var x = new XMLHttpRequest(); x.open(method, url, true);
      x.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
      if (body !== null) x.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=UTF-8');
      x.onloadend = settled;
      x.send(body);
    }
    send('POST', G + 'listeMissionExpert', 'sEcho=1&iDisplayStart=0', false);
    send('GET', '/SinAuto_MCMA/expertise/notification/ged', null, false);
    send('GET', '/SinAuto_MCMA/expertise/notification/alerte', null, true);
  }
  function loadForm() {
    xhr('POST', G + 'getMission/idMission/' + encodeURIComponent(M), null, function (s, t) {
      if (s !== 200) return;
      document.getElementById('mission').innerHTML = t;
      // the live fragment's FormElements.init(): SinAuto's date mask on .input-mask-date
      if (window.jQuery && jQuery.fn.mask) jQuery('.input-mask-date').mask('99/99/9999');
      var mutuelle = document.getElementById('MontantChargeMutuelle');
      if (mutuelle && mutuelle.getAttribute('data-mode') === 'missing') delete window.ChangeTvaRecup;
      var table = document.getElementById('RapportDetTable');
      document.getElementById('VehRepareI').addEventListener('change', function () {
        if (table) table.parentNode.style.display = this.checked ? '' : 'none';
      });
      document.querySelector('a.btn-success').addEventListener('click', function (e) { e.preventDefault(); addRow(); });
      if (table) loadTable();
    });
  }
  // EnregistrerMission as captured 2026-12-28 (jQuery as plain DOM): the
  // flags, EVERY input of #formExpertMission re-enabled, its serialize()
  // posted to expertEnregistrerMission, then the form reloaded.
  window.EnregistrerMission = function () {
    var form = document.getElementById('formExpertMission');
    var tva = document.getElementById('TvaRecup');
    if (tva) tva.value = checked('TvaRecupI') ? 'O' : 'N';
    Array.prototype.forEach.call(form.querySelectorAll('input, select, textarea'), function (el) { el.disabled = false; });
    var body = new URLSearchParams(new FormData(form)).toString();
    xhr('POST', G + 'expertEnregistrerMission', body, function (s, t) {
      if (s === 200 && JSON.parse(t).state === 'success') loadForm();
    });
  };
  // Cloturer: a final action (its request is never admitted).
  window.CloturerTraitementMission = function () {
    xhr('POST', G + 'expertCloturerMission', 'IdMission=' + encodeURIComponent(M), function () {});
  };
  document.addEventListener('DOMContentLoaded', function () {
    M = document.body.getAttribute('data-mission');
    background(loadForm);
  });
})();
"""


# The landing page as the portal serves it: its own script and inline code
# load the mission lists, poll notifications and GED, and load images.
SEARCH_PAGE_HTML = f"""<!doctype html><html><head>
<script src="{SEARCH_PAGE_SCRIPT}"></script>
<script>
(function () {{
  function post(url, body) {{
    var x = new XMLHttpRequest(); x.open('POST', url, true);
    x.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
    x.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=UTF-8');
    x.send(body);
  }}
  post('{SEARCH}', 'sEcho=1&iDisplayStart=0&iDisplayLength=10&ReferenceCie=&TypeMission=&Modereparation=&Matricule=');
  post('{BASE}/FrontExpert/listeMissionExpert', 'sEcho=1&iDisplayStart=0');
  fetch('{BASE}/notification/alerte', {{headers: {{'X-Requested-With': 'XMLHttpRequest'}}}});
  post('{BASE}/ged/listeDocuments', 'sEcho=1');
  new Image().src = '/SinAuto_MCMA/images/alerte.png';
}})();
</script></head>
<body><img src="{SEARCH_PAGE_IMAGE}"><table id="listeMissions"></table></body></html>"""


_MODE_INPUT = ('<input type="text" id="modeReparation" value="{label}" '
               'class="span12 form-control margin-bottom-0 padding-bottom-0 text-primary underline" readonly>')
_MONEY = "span12 form-control no-margin-bottom padding-bottom-0 margin-bottom-0 text-right input-mask-money"
_REPAIR_TABLE = ('<div style="display:none"><table id="RapportDetTable" class="dataTable">'
                 '<thead><tr><th>Rubrique</th><th>HT</th><th>Taxe</th><th>TTC</th><th>Taux</th><th>Vet</th>'
                 '<th></th><th></th></tr></thead><tbody></tbody></table></div>')
# Garage Conventionne only (sinauto.mamda-mcma.ma.har): the garage's devis
# table, the validated devis block and its own totals.
_GC_BLOCKS = ('<table id="DevisDetTable"><tbody></tbody></table>'
              '<fieldset id="blocDevisValide"><table id="DevisDetTableVal"><tbody></tbody></table></fieldset>'
              f'<input type="text" id="DevisMontantTTC" class="{_MONEY}" readonly>')
# The mission form's workflow markup, as captured 2026-12-28 (structure
# only). Each variant other than "normal" must cause zero saves.
MARKUPS = {
    "normal": {"labels": ["MODE NORMAL"], "divs": 2, "table": True, "gc": False},
    "gc": {"labels": ["GARAGE CONVENTIONN\u00c9"], "divs": 9, "table": True, "gc": True},
    "normal-label-on-gc-form": {"labels": ["MODE NORMAL"], "divs": 9, "table": True, "gc": True},
    "table-only": {"labels": [], "divs": 2, "table": True, "gc": False},
    "two-labels": {"labels": ["MODE NORMAL", "MODE NORMAL"], "divs": 2, "table": True, "gc": False},
}


# The live form's charge inputs (structure as captured; PartResponsabilite
# is a disabled select SinAuto sets, with these options).
CHARGE_DEFAULTS = {"part": "0", "tva_recup": False, "remise": ".0000", "mode": "native"}


def _charge_inputs(c: dict) -> str:
    options = "".join(f'<option value="{p}"{" selected" if p == c["part"] else ""}>{p}%</option>'
                      for p in ("0", "50", "100"))
    return (
        f'<input class="checkb" id="TvaRecupI" type="checkbox" onchange="ChangeTvaRecup();"'
        f'{" checked" if c["tva_recup"] else ""}><input id="TvaRecup" name="TvaRecup__S" type="hidden">'
        f'<input type="text" id="MontantFranchise" name="MontantFranchise__M" value=".0000" class="{_MONEY}" '
        'onchange="ChangeTvaRecup();">'
        f'<select id="PartResponsabilite" disabled>{options}</select>'
        f'<input type="text" id="MontantRemise" name="MontantRemise__M" value="{html.escape(c["remise"])}" '
        f'class="{_MONEY}" onkeyup="CalculerMontantCharge();">'
        f'<input type="text" id="MontantChargeSocietaire" name="MontantChargeSocietaire__M" value=".0000" '
        f'class="{_MONEY}" readonly>'
        f'<input type="text" id="MontantChargeMutuelle" name="MontantChargeMutuelle__M" value=".0000" '
        f'class="{_MONEY}" data-mode="{html.escape(c["mode"])}" readonly>'
    )


SAVED_HEADER = ("ReferenceDossier__S", "DateMECVeh__DA", "DateDevis__DA", "DateValDevis__DA", "DateFinTravaux__DA")


def _fragment(values: dict, markup: str = "normal", summary_bias: str = "0", charges: dict = None) -> str:
    v = {k: html.escape(str(x), quote=True) for k, x in values.items() if k != "header"}
    # the header fields as the portal last saved them (empty on a new mission)
    h = {name: html.escape(str((values.get("header") or {}).get(name, "")), quote=True) for name in SAVED_HEADER}
    m = MARKUPS[markup]
    return (
        # As captured: the header, summary and charge fields inside #formExpertMission, with the
        # live names (only named controls are serialized by Enregistrer); the repair table outside.
        '<form id="formExpertMission">'
        f'<input id="IdSinistre__I" name="IdSinistre__I" type="hidden" value="{v["id_sinistre"]}">'
        f'<input id="IdMission" name="IdMission__I" type="hidden" value="{v["id_mission"]}">'
        f'<input id="ReferenceMission__S" value="{v["reference_mission"]}" readonly>'
        f'<input id="MatriculeVeh" value="{v["matricule"]}" readonly>'
        f'<input type="text" id="ReferenceDossier" name="ReferenceDossier__S" value="{h["ReferenceDossier__S"]}">'
        # the live form repeats id="modeReparation" on form-group wrappers
        + "".join(_MODE_INPUT.format(label=html.escape(label)) for label in m["labels"])
        + '<div class="form-group" id="modeReparation"></div>' * m["divs"]
        + '<label><input type="checkbox" id="VehRepareI"> Vehicule repare</label>'
        f'<input id="Kilometrage" name="Kilometrage__I" value="{v.get("kilometrage", "")}">'
        f'<input type="text" id="DateFinTravaux" name="DateFinTravaux__DA" class="input-mask-date" '
        f'value="{h["DateFinTravaux__DA"]}">'
        f'<input type="text" id="DateMECVeh" name="DateMECVeh__DA" class="input-mask-date" '
        f'value="{h["DateMECVeh__DA"]}">'
        f'<input id="DateDevis" type="text" name="DateDevis__DA" value="{h["DateDevis__DA"]}">'
        f'<input id="DateValDevis" type="text" name="DateValDevis__DA" value="{h["DateValDevis__DA"]}">'
        + (_GC_BLOCKS if m["gc"] else "")
        # the summary the page fills after each saved row (no summary #MontantTTC exists)
        + f'<input type="text" id="MontantReparation" name="MontantReparation__M" class="{_MONEY}" '
        f'onkeyup="CalculerMontantCharge();" data-bias="{html.escape(summary_bias)}" readonly>'
        f'<input type="text" id="MontantTVA" name="MontantTVA__M" class="{_MONEY}" readonly>'
        f'<input type="text" id="MontantVetusteTotal" name="MontantVetuste__M" class="{_MONEY}" '
        'onkeyup="CalculerMontantCharge();" readonly>'
        + _charge_inputs(dict(CHARGE_DEFAULTS, **(charges or {})))
        + '<a href="#" id="Enregistrer" class="btn btn-sm btn-dark-azure" '
        'onclick="EnregistrerMission(); return false;">Enregistrer</a>'
        '<a href="#" id="CloturerRapport" class="btn btn-sm btn-cloture" '
        'onclick="CloturerTraitementMission(); return false;">Cl\u00f4turer</a>'
        '</form>'
        + '<a href="#" class="btn btn-success">Ajouter +</a>'
        + (_REPAIR_TABLE if m["table"] else "")
    )


class _Server:
    def __init__(self) -> None:
        self.log: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else ""
                path = urlsplit(self.path).path
                outer.log.append((self.command, path))
                status, headers, payload = outer.answer(self.command, path, self.headers, body)
                data = payload.encode("utf-8")
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _serve
            do_POST = _serve

            def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler's name
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def answer(self, method, path, headers, body) -> tuple:
        return 404, {"Content-Type": "text/plain"}, "not found"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()


class _Portal(_Server):
    def __init__(self) -> None:
        super().__init__()
        self.search_rows = [_row(), *DECOYS]
        self.form = {"id_sinistre": ID_SINISTRE, "id_mission": ID_MISSION,
                     "reference_mission": MISSION_REF + "  ", "matricule": PORTAL_PLATE}
        self.saved: list = []
        self.store_override: dict = {}
        self.overrides: dict = {}
        self.search_bodies: list = []
        self.index_background = False
        self.create_reply: dict = {}
        self.create_bodies: list = []
        self.open_at_review: list = []
        self.markup = "normal"
        self.summary_bias = "0"
        self.charges: dict = {}
        self.charges_at_review: list = []
        self.part_at_close: list = []
        self.enregistrer_bodies: list = []
        self.update_bodies: list = []
        self.delete_bodies: list = []
        self._next = 6100900

    def writes(self) -> list:
        return [entry for entry in self.log if entry == ("POST", SAVE)]

    def unexpected(self) -> list:
        """Anything the portal received beyond the lookup, the mission
        page, its reads, the dropdown and the creates -- e.g. a final
        action, an edit or a delete."""
        allowed = {("GET", SEARCH_PAGE), ("POST", SEARCH), ("GET", OPEN), ("GET", INDEX), ("GET", SCRIPT),
                   ("GET", JQUERY), ("GET", MASKEDINPUT),
                   ("POST", FORM), ("POST", ROWS), ("POST", DROPDOWN), ("POST", SAVE)}
        return [entry for entry in self.log if entry not in allowed]

    def answer(self, method, path, headers, body) -> tuple:
        html_ct = {"Content-Type": "text/html; charset=UTF-8"}
        xrw = headers.get("X-Requested-With") == "XMLHttpRequest"
        if (method, path) in self.overrides:
            return self.overrides[(method, path)]
        if (method, path) == ("GET", SEARCH_PAGE):
            return 200, html_ct, SEARCH_PAGE_HTML
        if (method, path) == ("GET", SEARCH_PAGE_SCRIPT):
            return 200, {"Content-Type": "application/javascript"}, "window.frontExpertLoaded = true;"
        if (method, path) == ("POST", SEARCH):
            self.search_bodies.append((body, headers.get("X-Requested-With")))
            fields = dict(parse_qsl(body, keep_blank_values=True))
            if not xrw or set(fields) != {"ReferenceCie", "TypeMission", "Modereparation", "Matricule"}:
                return 400, {}, "bad search"
            return 200, html_ct, json.dumps({"sEcho": 1, "aaData": self.search_rows})
        if (method, path) == ("GET", OPEN):
            return 302, {"Location": INDEX, "Set-Cookie": f"SEL={ID_MISSION}; Path=/"}, ""
        if (method, path) == ("GET", INDEX):
            if f"SEL={ID_MISSION}" not in (headers.get("Cookie") or ""):
                return 403, {}, "no selection"
            # The live index declares its favicon; a visible Chromium fetches it itself.
            return 200, html_ct, (f'<!doctype html><html><head><link rel="icon" href="{FAVICON}">'
                                  f'<script src="{JQUERY}"></script><script src="{MASKEDINPUT}"></script>'
                                  f'<script src="{SCRIPT}"></script></head>'
                                  f'<body data-mission="{ID_MISSION}" data-background='
                                  f'"{1 if self.index_background else 0}"><div id="mission"></div></body></html>')
        if method == "GET" and path in VENDOR_SCRIPTS:
            return 200, {"Content-Type": "application/javascript"}, VENDOR_SCRIPTS[path]
        if (method, path) == ("GET", SCRIPT):
            return 200, {"Content-Type": "application/javascript"}, PAGE_JS
        if (method, path) == ("POST", FORM):
            if not xrw or body:
                return 400, {}, "bad form load"
            return 200, html_ct, _fragment(self.form, self.markup, self.summary_bias, self.charges)
        if (method, path) == ("POST", ROWS):
            if dict(parse_qsl(body)) != {"IdMission": ID_MISSION}:
                return 400, {}, "bad rows read"
            return 200, html_ct, json.dumps({"aaData": self.saved})
        if (method, path) == ("POST", DROPDOWN):
            if not xrw or body:
                return 400, {}, "bad dropdown read"
            return 200, html_ct, json.dumps([{"IdRubrique": k, "LibRubrique": v} for k, v in LABELS.items()])
        if (method, path) == ("POST", SAVE):
            self.create_bodies.append(body)
            pairs = parse_qsl(body, keep_blank_values=True)
            if not xrw or [name for name, _ in pairs] != CREATE_FIELDS:
                return 400, {}, "bad create"
            fields = dict(pairs)
            ht, taxe = Decimal(fields["MontantHT"]), Decimal(fields["Taxe"] or "0")
            row_id = str(self._next)
            self._next += 1
            row = {"IdRapportDefDet": row_id, "IdRubrique": fields["IdRubrique"],
                   "LibRubrique": fields["LibRubrique"], "MontantHT": f"{ht:.4f}", "Taxe": f"{taxe:.4f}",
                   "MontantTTC": f"{ht + taxe:.4f}", "TauxVetuste": ".0000", "MontantVetuste": ".0000"}
            row.update(self.store_override.get(fields["IdRubrique"], {}))
            reply = {"isError": False, "msg": "Le d\u00e9tail Rapport a \u00e9t\u00e9 cr\u00e9\u00e9 avec succ\u00e8s !",
                     "statut": "success", "IdRapportDefDet": row_id}
            reply.update(self.create_reply)
            if reply["statut"] == "success":
                self.saved.append(row)
            return 200, html_ct, json.dumps(reply)
        if (method, path) in (("POST", UPDATE), ("POST", DELETE)):
            # The captured answers: {"isError": false, "msg", "statut": "success"}; this mission's rows only.
            update = path == UPDATE
            (self.update_bodies if update else self.delete_bodies).append(body)
            pairs = parse_qsl(body, keep_blank_values=True)
            fields = dict(pairs)
            mine = [r for r in self.saved if r["IdRapportDefDet"] == fields.get("IdRapportDefDet")]
            if (not xrw or [n for n, _ in pairs] != (UPDATE_FIELDS if update else DELETE_FIELDS) or not mine
                    or (update and fields["IdMission"] != ID_MISSION)):
                return 200, html_ct, json.dumps({"isError": True, "msg": "refus\u00e9", "statut": "error"})
            if update:
                ht, taxe = Decimal(fields["MontantHT"]), Decimal(fields["Taxe"] or "0")
                mine[0].update({"IdRubrique": fields["IdRubrique"], "LibRubrique": fields["LibRubrique"],
                                "MontantHT": f"{ht:.4f}", "Taxe": f"{taxe:.4f}", "MontantTTC": f"{ht + taxe:.4f}"})
            else:
                self.saved.remove(mine[0])
            return 200, html_ct, json.dumps({"isError": False, "msg": "ok", "statut": "success"})
        if (method, path) == ("GET", FAVICON):
            return 200, {"Content-Type": "image/x-icon"}, "ico"
        if (method, path) == ("POST", ENREGISTRER):
            # The state consumed by EnregistrerMission() in the live save reply.
            self.enregistrer_bodies.append(body)
            pairs = parse_qsl(body, keep_blank_values=True)
            fields = dict(pairs)
            if not xrw or fields.get("IdMission__I") != ID_MISSION or len(pairs) != len(fields):
                return 200, html_ct, json.dumps({"state": "error", "message": "bad save"})
            self.form["kilometrage"] = fields.get("Kilometrage__I", "")
            self.form["header"] = {name: fields.get(name, "") for name in SAVED_HEADER}
            return 200, html_ct, json.dumps({"state": "success", "message": "Mission enregistr\u00e9e"})
        return super().answer(method, path, headers, body)


class _Permit:
    account_id = "acct-mcma-oujda"

    async def assert_valid(self):
        return None


def _plan(form_fields=()) -> WriterPlanData:
    return WriterPlanData(
        repair_workflow=RepairWorkflow.MODE_NORMAL,
        row_intents=tuple(
            PortalRowIntent(RubriqueId(r), Money(Decimal(h)), Money(Decimal(t)), Money(Decimal("0")))
            for r, h, t in PLAN
        ),
        form_field_intents=tuple(form_fields),
    )


def _expected() -> ExpectedIdentity:
    return ExpectedIdentity(
        registration=RegistrationPlate(DOSSIER_PLATE), id_sinistre=IdSinistre(ID_SINISTRE),
        mission_reference=MissionReference(MISSION_REF), claim_reference=ClaimReference(CLAIM_REF),
    )


# What the page's PartResponsabilite select holds when the canary closes its window.
_READ_PART_JS = """() => { const el = document.getElementById('PartResponsabilite');
    return el ? {value: el.value, disabled: el.disabled} : null; }"""


def _watch_close(browser, part_at_close: list) -> None:
    """Reads the select just before the canary closes its context (the run
    has no other moment the test can see once it ends)."""
    real_new_context = browser.new_context

    async def new_context(*args, **kwargs):
        context = await real_new_context(*args, **kwargs)
        real_close = context.close

        async def close(*cargs, **ckwargs):
            token = ACTOR.set("test")
            try:
                for page in context.pages:
                    if not page.is_closed():
                        try:
                            part_at_close.append(await page.evaluate(_READ_PART_JS))
                        except Exception:
                            pass
            finally:
                ACTOR.reset(token)
            return await real_close(*cargs, **ckwargs)

        context.close = close
        return context

    browser.new_context = new_context


# Every Page call is attributed to its caller: the agent, or the simulated
# employee (a context variable set in the employee's own task only).
ACTOR = contextvars.ContextVar("actor", default="agent")
_RECORDED_PAGE_CALLS = ("evaluate", "evaluate_handle", "locator", "click", "fill", "type", "press", "check",
                        "select_option", "dispatch_event", "query_selector", "query_selector_all",
                        "wait_for_selector", "wait_for_function", "goto", "reload", "set_content")


def _record_page_calls(browser, calls: list, takeover) -> None:
    """Records (actor, method, takeover state) for every listed Page call."""
    real_new_context = browser.new_context

    async def new_context(*args, **kwargs):
        context = await real_new_context(*args, **kwargs)
        real_new_page = context.new_page

        async def new_page(*pargs, **pkwargs):
            page = await real_new_page(*pargs, **pkwargs)
            for name in _RECORDED_PAGE_CALLS:
                real = getattr(page, name)

                def wrapper(*a, _real=real, _name=name, **k):
                    state = takeover.state.value if takeover is not None else None
                    calls.append((ACTOR.get(), _name, state))
                    return _real(*a, **k)

                setattr(page, name, wrapper)
            return page

        context.new_page = new_page
        return context

    browser.new_context = new_context


def _canary(portal: _Portal, extra_fields: tuple = (), *, takeover=None, employee=None,
            page_calls: list = None) -> tuple:
    """Runs the canary; returns (outcome, evidence, requested headless flags).
    With `takeover` (the runner's real gate) the run goes through the
    runner's run_with_takeover; `employee(page, gate)` then runs as the
    person at the workstation once READY is confirmed, and closes the window."""
    requested: list = []
    browsers: list = []
    open_at_review: list = []
    calls = page_calls if page_calls is not None else []

    @asynccontextmanager
    async def launcher(*, headless):
        requested.append(headless)
        # Visible exactly as requested when a display exists (the isolation
        # runner provides a virtual one); otherwise the same Chromium headless.
        async with launch_browser(headless=headless if os.environ.get("DISPLAY") else True) as browser:
            browsers.append(browser)
            _watch_close(browser, portal.part_at_close)
            _record_page_calls(browser, calls, takeover)
            yield browser

    async def on_ready():
        # The SinAuto window is still open for the employee at review time.
        pages = [p for c in browsers[0].contexts for p in c.pages]
        open_at_review.append(len(pages) == 1 and not pages[0].is_closed())
        # What the employee sees in the charge fields, and what SinAuto's own function last wrote there.
        token = ACTOR.set("test")   # the test's own read, in the canary's task: scoped
        try:
            portal.charges_at_review.append(await pages[0].evaluate("""() => {
                const f = (id) => { const el = document.getElementById(id);
                    return {value: el.value, native: el.getAttribute('data-native')}; };
                return {mutuelle: f('MontantChargeMutuelle'), societaire: f('MontantChargeSocietaire')};
            }"""))
        finally:
            ACTOR.reset(token)
        if employee is not None and not isinstance(employee, _AfterReady):
            return                  # she is already acting; she closes the window herself
        if employee is not None:
            # READY is confirmed: the employee acts in her own task (the run_with_takeover
            # wrapper arms the gate as soon as this callback returns).
            asyncio.get_running_loop().create_task(_as_employee(employee, pages[0], takeover, browsers))
            return
        for context in list(browsers[0].contexts):  # the employee closes the reviewed window
            await context.close()

    evidence: list = []
    field = FormFieldIntent(FormFieldSelector.KILOMETRAGE, "85000",
                            (RepairWorkflow.MODE_NORMAL, RepairWorkflow.GARAGE_CONVENTIONNE))

    async def run(ready, signal):
        return await _run_canary(
            {"cookies": [], "origins": []}, host=portal.host, expected_identity=_expected(),
            writer_plan=_plan((field, *extra_fields)),
            writer_account=require_mcma_writer_account("acct-mcma-oujda", entity="MCMA", active=True),
            permit=_Permit(), on_ready_for_review=ready, on_phase=lambda phase: None,
            on_evidence=evidence.append, launcher=launcher, driver_factory=ModeNormalLiveDriver,
            abort_hold_seconds=0.5 if employee is None else 8.0, readback_attempts=10,
            readback_interval_ms=200, clock=time.monotonic, takeover=signal,
        )

    async def go():
        if takeover is None:
            return await asyncio.wait_for(run(on_ready, None), timeout=180)
        if employee is not None and not isinstance(employee, _AfterReady):
            # an employee who acts from the start, whatever the run does
            asyncio.get_running_loop().create_task(_as_employee(employee, None, takeover, browsers))
        return await asyncio.wait_for(run_with_takeover(takeover, run, on_ready), timeout=180)

    outcome = asyncio.run(go())
    portal.open_at_review = open_at_review
    return outcome, evidence[-1], requested


class _AfterReady:
    """An employee who acts once READY is confirmed (the normal case)."""

    def __init__(self, act):
        self.act = act

    async def __call__(self, page, gate):
        return await self.act(page, gate)


async def _as_employee(employee, page, gate, browsers) -> None:
    ACTOR.set("employee")
    try:
        if page is None:                       # acting from the start: wait for the window
            for _ in range(400):
                pages = [p for b in browsers for c in b.contexts for p in c.pages]
                if pages:
                    page = pages[0]
                    break
                await asyncio.sleep(0.05)
        await employee(page, gate)
    finally:
        for context in [c for b in browsers for c in b.contexts]:   # she closes the window
            try:
                await context.close()
            except Exception:
                pass


def _paths(server) -> list:
    return list(server.log)


def _why(evidence: dict, portal: "_Portal") -> str:
    """Safe diagnostics for a failed assertion: the guard's non-ALLOW
    decisions and what the fixture portal received."""
    denied = [(r["phase"], r["decision"], r["reason"], r["method"], r["path"], r["resource_type"])
              for r in evidence["records"] if r["decision"] != "ALLOW"]
    return f"reason={evidence['reason']} denied={denied} received={portal.log}"


def test_the_complete_fill_is_verified_and_stops_at_review_with_zero_final_actions():
    """The supervised plan, end to end in real Chromium: three creates,
    each bound to the verified mission and its planned row, each answered
    with a new row id the reloaded table then holds; totals 2,856.00 TTC;
    READY_FOR_HUMAN_REVIEW with the window still open; and the portal
    received nothing but the allowlisted requests."""
    with _Portal() as portal:
        outcome, evidence, requested = _canary(portal)
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert requested == [False]  # the visible browser
    assert portal.open_at_review == [True]
    assert evidence["rows_written"] == 3
    assert len(portal.writes()) == 3
    assert [(r["IdRubrique"], Decimal(r["MontantHT"]), Decimal(r["Taxe"])) for r in portal.saved] == [
        (r, Decimal(h), Decimal(t)) for r, h, t in PLAN
    ]
    # option.text drops the portal label's trailing space; the policy compares normalized labels
    assert [r["LibRubrique"].strip() for r in portal.saved] == [LABELS[r].strip() for r, _, _ in PLAN]
    assert sum(Decimal(r["MontantTTC"]) for r in portal.saved) == Decimal("2856.00")
    sent = [dict(parse_qsl(b, keep_blank_values=True)) for b in portal.create_bodies]
    assert [b["IdMission"] for b in sent] == [ID_MISSION] * 3
    # MontantTTC as the live page computes it: its own CalculerMontantTTC() on keyup, a plain number
    assert [b["MontantTTC"] for b in sent] == ["1200", "1080", "576"]
    assert portal.unexpected() == []  # zero final-action, edit or delete requests
    # the DRY_RUN lookup, step for step, before the mission page
    assert _paths(portal)[:4] == [("GET", SEARCH_PAGE), ("POST", SEARCH), ("GET", OPEN), ("GET", INDEX)]
    creates = [r for r in evidence["records"] if r["reason"] == "ROW_CREATE"]
    assert [r["row_index"] for r in creates] == [0, 1, 2]
    assert all(r["path"] == SAVE and r["status"] == 200 for r in creates)
    dropdowns = [r for r in evidence["records"] if r["reason"] == "RUBRIQUE_LIST_READ"]
    assert len(dropdowns) == 3 and all(r["status"] == 200 for r in dropdowns)
    # the favicon the visible browser asks for is blocked, recorded, and never fatal
    favicon = [r for r in evidence["records"] if r["reason"] == "FAVICON_DENIED"]
    assert favicon and all(r["decision"] == "DENY" and r["resource_type"] == "other" for r in favicon), \
        _why(evidence, portal)
    assert ("GET", FAVICON) not in _paths(portal)
    assert not [r for r in evidence["records"]
                if r["decision"] != "ALLOW" and r["phase"] != "REVIEW" and r["reason"] != "FAVICON_DENIED"]


def test_the_search_landing_page_is_inert_and_only_the_exact_search_runs():
    """Regression for the live stop in SEARCH: the landing page's own
    script, images, mission lists, notification and GED requests never
    leave the browser; the agent's four-field search is sent exactly once
    and the fill still reaches review."""
    with _Portal() as portal:
        outcome, evidence, requested = _canary(portal)
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert requested == [False]
    assert portal.search_bodies == [
        ("ReferenceCie=&TypeMission=&Modereparation=&Matricule=11111", "XMLHttpRequest"),
    ]
    received = _paths(portal)
    assert received.count(("POST", SEARCH)) == 1
    for path in (SEARCH_PAGE_SCRIPT, SEARCH_PAGE_IMAGE, *BACKGROUND[1:]):
        assert not [entry for entry in received if entry[1] == path], path
    assert not [r for r in evidence["records"]
                if r["phase"] == "SEARCH" and r["decision"] != "ALLOW" and r["reason"] != "FAVICON_DENIED"]
    # ...while the verified mission index ran its real scripts.
    assert ("GET", SCRIPT) in received and ("POST", FORM) in received and ("POST", ROWS) in received
    assert len(portal.writes()) == 3 and portal.unexpected() == []


def test_the_index_background_requests_never_reach_the_portal_and_the_fill_completes():
    """Regression for the second live stop: the verified index sends
    listeMissionExpert, notification/ged and notification/alerte before its
    form load. All three are blocked; their denials are recorded, not
    fatal; getMission completes, identity and workflow pass, and the fill
    reaches review."""
    with _Portal() as portal:
        portal.index_background = True
        outcome, evidence, requested = _canary(portal)
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert requested == [False]
    received = _paths(portal)
    assert not set(INDEX_BACKGROUND) & set(received)  # zero of them reached the server
    tolerated = [r for r in evidence["records"] if r["reason"] == "INDEX_INIT_BACKGROUND_DENIED"]
    assert {(r["method"], r["path"]) for r in tolerated} == set(INDEX_BACKGROUND)
    assert all(r["decision"] == "DENY" and r["phase"] == "SEARCH" for r in tolerated)
    # the form load came after them and completed; nothing else was refused
    first_form = next(r for r in evidence["records"] if r["reason"] == "MISSION_FORM_READ")
    assert first_form["status"] == 200 and first_form["t_ms"] >= max(r["t_ms"] for r in tolerated)
    assert not [r for r in evidence["records"]
                if r["decision"] != "ALLOW" and r["reason"] not in ("INDEX_INIT_BACKGROUND_DENIED", "FAVICON_DENIED")]
    assert ("POST", FORM) in received
    assert len(portal.writes()) == 3 and portal.unexpected() == []
    assert [(r["IdRubrique"], Decimal(r["MontantHT"]), Decimal(r["Taxe"])) for r in portal.saved] == [
        (r, Decimal(h), Decimal(t)) for r, h, t in PLAN
    ]


def _ambiguous(portal):
    portal.search_rows.append(_row(IdSinistre="4810999", IdMission="5199999"))


@pytest.mark.parametrize("configure,reason", [
    (_ambiguous, "AMBIGUOUS_CANDIDATES"),
    (lambda portal: portal.search_rows.clear(), "NO_MATCHING_CANDIDATE"),
    (lambda portal: portal.form.update({"id_mission": "5199999"}), "FORM_MISSION_MISMATCH"),
    (lambda portal: portal.form.update({"matricule": "22222-B-2"}), "FORM_PLATE_MISMATCH"),
    (lambda portal: portal.form.update({"reference_mission": "MCMTEST00999"}), "FORM_MISSION_REFERENCE_MISMATCH"),
], ids=["ambiguous", "no-match", "wrong-mission-id", "wrong-plate", "wrong-reference"])
def test_a_wrong_or_ambiguous_mission_causes_zero_writes(configure, reason):
    with _Portal() as portal:
        configure(portal)
        outcome, evidence, _ = _canary(portal)
    assert outcome == "IDENTITY_FAILED", _why(evidence, portal)
    assert evidence["reason"] == reason, _why(evidence, portal)
    assert evidence["rows_written"] == 0
    assert portal.writes() == [] and portal.create_bodies == []
    assert not [r for r in evidence["records"] if r["reason"] in ("ROW_CREATE", "RUBRIQUE_LIST_READ")]
    assert portal.unexpected() == []
    if reason in ("AMBIGUOUS_CANDIDATES", "NO_MATCHING_CANDIDATE"):
        assert _paths(portal) == [("GET", SEARCH_PAGE), ("POST", SEARCH)]  # no mission was ever opened


@pytest.mark.parametrize("markup,reason", [
    ("gc", "WORKFLOW_NOT_MODE_NORMAL"),
    ("normal-label-on-gc-form", "WORKFLOW_INDETERMINATE_CONFLICTING_MARKERS"),
    ("table-only", "WORKFLOW_INDETERMINATE_MODE_FIELD_COUNT"),
    ("two-labels", "WORKFLOW_INDETERMINATE_MODE_FIELD_COUNT"),
])
def test_a_mismatched_or_ambiguous_workflow_causes_zero_saves(markup, reason):
    """The real form markup in real Chromium: the verified mission, but a
    form that is not plainly Mode Normal. #RapportDetTable is on every
    variant (the Garage Conventionne form has it too), so the table alone
    never lets the fill start."""
    with _Portal() as portal:
        portal.markup = markup
        outcome, evidence, _ = _canary(portal)
    assert outcome == "IDENTITY_FAILED", _why(evidence, portal)
    assert evidence["reason"] == reason, _why(evidence, portal)
    assert evidence["rows_written"] == 0
    assert portal.writes() == [] and portal.create_bodies == []
    assert ("POST", DROPDOWN) not in _paths(portal)
    assert not [r for r in evidence["records"] if r["reason"] in ("ROW_CREATE", "RUBRIQUE_LIST_READ")]
    assert portal.unexpected() == []
    assert ("POST", FORM) in _paths(portal)  # the form was loaded and read; the workflow check refused it


def test_the_summary_is_read_where_the_live_page_writes_it():
    """The live page writes the rows' TTC total to #MontantReparation (no
    summary #MontantTTC exists). A summary that disagrees with the plan
    stops the run after the saves -- never READY_FOR_HUMAN_REVIEW."""
    with _Portal() as portal:
        portal.summary_bias = "10"
        outcome, evidence, _ = _canary(portal)
    assert outcome == "WRITE_ABORTED", _why(evidence, portal)
    assert evidence["reason"] == "SUMMARY_TTC_MISMATCH", _why(evidence, portal)
    assert portal.open_at_review == []
    assert portal.unexpected() == []


# The plan saves 2,380.00 HT + 476.00 TVA = 2,856.00 TTC, no vetuste. With
# SinAuto's captured rule (Arrete = TTC - vetuste [- TVA if recuperable];
# societaire = Arrete x part / 100 + vetuste [+ TVA]; mutuelle = TTC -
# societaire - remise, floored at 0), computed by hand:
CHARGE_CASES = [
    # part, TVA recuperable, remise -> societaire, mutuelle
    ({"part": "0"}, "0", "2856"),
    ({"part": "100"}, "2856", "0"),                          # Charge mutuelle = 0 is the correct result
    ({"part": "50", "tva_recup": True}, "1666", "1190"),     # 2380 x 50% + 476 ; 2856 - 1666
    ({"part": "50", "remise": "100"}, "1428", "1328"),       # 2856 x 50% ; 2856 - 1428 - 100
]


@pytest.mark.parametrize("inputs,societaire,mutuelle", CHARGE_CASES,
                         ids=["part-0", "part-100-mutuelle-0", "part-50-tva-recuperable", "part-50-remise"])
def test_sinauto_calculates_both_charges_after_the_fill_and_the_run_stops_at_review(inputs, societaire, mutuelle):
    """After the last saved row has reloaded and the header field is set,
    the runner calls SinAuto's own ChangeTvaRecup(); both charge fields
    then hold SinAuto's result for the form's inputs, written only by
    SinAuto, and the run stops at READY_FOR_HUMAN_REVIEW with the window
    open and nothing final sent."""
    with _Portal() as portal:
        portal.charges = inputs
        outcome, evidence, _ = _canary(portal)
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert portal.open_at_review == [True]
    assert len(portal.writes()) == 3
    [seen] = portal.charges_at_review
    assert Decimal(seen["societaire"]["value"]) == Decimal(societaire)
    assert Decimal(seen["mutuelle"]["value"]) == Decimal(mutuelle)
    for field in seen.values():  # nothing but SinAuto's own function wrote them
        assert field["native"] is not None and field["value"] == field["native"]
    assert portal.unexpected() == []
    # the charge fields and their values never reach the evidence
    assert "MontantCharge" not in json.dumps(evidence)


@pytest.mark.parametrize("mode,reason", [("missing", "CHARGE_RECALC_MISSING"),
                                         ("stale", "CHARGE_SPLIT_INCONSISTENT")])
def test_a_charge_split_sinauto_did_not_recalculate_never_reaches_review(mode, reason):
    with _Portal() as portal:
        portal.charges = {"mode": mode}
        outcome, evidence, _ = _canary(portal)
    assert outcome == "WRITE_ABORTED", _why(evidence, portal)
    assert evidence["reason"] == reason, _why(evidence, portal)
    assert portal.open_at_review == []
    assert portal.unexpected() == []


def _part_intent(value: str) -> FormFieldIntent:
    return FormFieldIntent(FormFieldSelector.PART_RESPONSABILITE, value,
                           (RepairWorkflow.MODE_NORMAL, RepairWorkflow.GARAGE_CONVENTIONNE))


def test_a_locked_part_responsabilite_at_0_with_a_plan_asking_100_saves_nothing():
    """The live select is disabled; SinAuto holds 0 %, the dossier plan asks
    for 100 %. The run stops before any click or save, naming both values,
    and the select still holds 0 % when the window closes."""
    with _Portal() as portal:
        portal.charges = {"part": "0"}
        outcome, evidence, _ = _canary(portal, (_part_intent("100"),))
    assert outcome == "PART_RESPONSABILITE_LOCKED_0_PLAN_100", _why(evidence, portal)
    assert evidence["reason"] == "PART_RESPONSABILITE_LOCKED_0_PLAN_100"
    assert evidence["rows_written"] == 0
    assert portal.writes() == [] and portal.create_bodies == [] and portal.saved == []
    assert ("POST", DROPDOWN) not in _paths(portal)
    assert not [r for r in evidence["records"] if r["reason"] in ("ROW_CREATE", "RUBRIQUE_LIST_READ")]
    assert portal.part_at_close == [{"value": "0", "disabled": True}]
    assert portal.open_at_review == []
    assert portal.unexpected() == []


@pytest.mark.parametrize("planned", ["100", None], ids=["plan-agrees", "not-planned"])
def test_a_locked_part_responsabilite_that_agrees_is_kept_and_sinauto_calculates_both_charges(planned):
    with _Portal() as portal:
        portal.charges = {"part": "100"}
        outcome, evidence, _ = _canary(portal, () if planned is None else (_part_intent(planned),))
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert len(portal.writes()) == 3
    [seen] = portal.charges_at_review
    assert Decimal(seen["societaire"]["value"]) == Decimal("2856")   # 100 %: SinAuto puts it all on the societaire
    assert Decimal(seen["mutuelle"]["value"]) == Decimal("0")
    assert all(f["value"] == f["native"] for f in seen.values())
    assert portal.part_at_close == [{"value": "100", "disabled": True}]
    assert portal.unexpected() == []


def test_an_unexpected_open_redirect_reaches_no_destination_and_writes_nothing():
    with _Server() as trap:
        with _Portal() as portal:
            portal.overrides[("GET", OPEN)] = (302, {"Location": f"http://{trap.host}/SinAuto_MCMA/login"}, "")
            outcome, evidence, _ = _canary(portal)
    assert outcome == "WRITE_ABORTED"
    assert evidence["reason"] == "UNEXPECTED_REDIRECT"
    assert trap.log == []
    assert portal.writes() == []
    assert _paths(portal)[-1] == ("GET", OPEN)


def test_a_saved_amount_that_differs_from_the_plan_stops_the_fill():
    with _Portal() as portal:
        portal.store_override["7"] = {"MontantHT": "1300.0000", "MontantTTC": "1540.0000"}
        outcome, evidence, _ = _canary(portal)
    assert outcome == "WRITE_ABORTED", _why(evidence, portal)
    assert evidence["reason"] == "READBACK_SAVED_ROW_MISMATCH", _why(evidence, portal)
    assert len(portal.writes()) == 2  # rubrique 2, then 7 -- nothing after the mismatch
    assert portal.unexpected() == []


def test_a_repair_table_that_is_not_empty_causes_zero_writes():
    with _Portal() as portal:
        portal.saved.append({"IdRapportDefDet": "6100001", "IdRubrique": "2", "LibRubrique": LABELS["2"],
                             "MontantHT": "1000.0000", "Taxe": "200.0000", "MontantTTC": "1200.0000",
                             "TauxVetuste": ".0000", "MontantVetuste": ".0000"})
        outcome, evidence, _ = _canary(portal)
    assert outcome == "WRITE_ABORTED", _why(evidence, portal)
    assert evidence["reason"] == "REPAIR_TABLE_NOT_EMPTY", _why(evidence, portal)
    assert portal.writes() == [] and portal.unexpected() == []


def test_a_create_the_portal_rejects_stops_the_fill():
    with _Portal() as portal:
        portal.create_reply = {"isError": True, "statut": "error"}
        outcome, evidence, _ = _canary(portal)
    assert outcome == "WRITE_ABORTED", _why(evidence, portal)
    assert evidence["reason"] == "READBACK_ROW_CREATE_REJECTED", _why(evidence, portal)
    assert len(portal.writes()) == 1 and portal.saved == [] and portal.unexpected() == []


# --------------------------------------------------------------------- #
# "Prendre la main": the same window becomes the employee's after READY
# --------------------------------------------------------------------- #

async def _until(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


_READ_KM_JS = """() => { const el = document.getElementById('Kilometrage');
    return {value: el.value, served: el.getAttribute('value')}; }"""


def _manual_records(evidence):
    return [(r["decision"], r["reason"], r["method"], r["path"], r["status"])
            for r in evidence["records"] if r["phase"] == "MANUAL" and r["resource_type"] != "script"]


# The four Mode Normal header fields (synthetic values), by the form name Enregistrer posts.
HEADER_VALUES = {"ReferenceDossier": "ES00042", "DateMECVeh": "03/02/2015", "DateDevis": "09/12/2026",
                 "DateValDevis": "10/12/2026"}
_READ_HEADERS_JS = """(ids) => Object.fromEntries(ids.map((id) => {
    const el = document.getElementById(id);
    return [id, {value: el.value, served: el.getAttribute('value')}];
}))"""
# SinAuto's own jquery.maskedinput keeps its handler under this data key once .mask() ran.
_MASKED_JS = "() => !!(window.jQuery && jQuery('#DateMECVeh').data('rawMaskFn'))"


def test_after_the_takeover_the_employee_saves_kilometrage_in_the_same_window_and_the_agent_sends_nothing():
    states: list = []
    gate = HumanTakeoverGate(on_change=states.append)
    seen: dict = {}

    async def act(page, gate):
        # The button is enabled once central has confirmed READY_FOR_HUMAN_REVIEW.
        await _until(lambda: gate.state is TakeoverState.ARMED)
        seen["agent_value"] = (await page.evaluate(_READ_KM_JS))["value"]
        seen["headers_at_review"] = await page.evaluate(_READ_HEADERS_JS, list(HEADER_VALUES))
        seen["masked_at_review"] = await page.evaluate(_MASKED_JS)
        assert gate.request() is True                         # "Prendre la main"
        await _until(lambda: gate.state is TakeoverState.MANUAL)
        reloads = portal.log.count(("POST", FORM))
        await page.fill("#Kilometrage", "91000")              # she changes Kilometrage ...
        await page.click("#Enregistrer")                      # ... and clicks Enregistrer herself
        await _until(lambda: portal.log.count(("POST", FORM)) > reloads)
        await _until(lambda: page.evaluate("() => document.getElementById('Kilometrage')"
                                           ".getAttribute('value') === '91000'"))
        seen["reloaded"] = await page.evaluate(_READ_KM_JS)
        seen["headers_reloaded"] = await page.evaluate(_READ_HEADERS_JS, list(HEADER_VALUES))
        seen["masked_reloaded"] = await page.evaluate(_MASKED_JS)
        seen["part_after_save"] = await page.evaluate(_READ_PART_JS)
        await page.click("#CloturerRapport")                  # a final action: stays blocked
        await asyncio.sleep(1.0)

    headers = {
        FormFieldSelector.REFERENCE_DOSSIER: "ES00042",
        FormFieldSelector.DATE_MEC_VEH: "03/02/2015",
        FormFieldSelector.DATE_DEVIS: "09/12/2026",
        FormFieldSelector.DATE_VALIDATION_DEVIS: "10/12/2026",
    }
    extra_fields = tuple(FormFieldIntent(key, value, (RepairWorkflow.MODE_NORMAL,)) for key, value in headers.items())
    calls: list = []
    with _Portal() as portal:
        outcome, evidence, _ = _canary(portal, extra_fields, takeover=gate, employee=_AfterReady(act), page_calls=calls)
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert evidence["takeover"] == "MANUAL"
    assert states[:3] == [TakeoverState.ARMED, TakeoverState.REQUESTED, TakeoverState.MANUAL]
    assert states[-1] is TakeoverState.IDLE                    # the run is over: the button is off
    # the same window: the agent's own fill was still there when she took over
    assert seen["agent_value"] == "85000"
    # her Enregistrer: SinAuto's own serialize() of the form, bound to this mission
    [body] = portal.enregistrer_bodies
    pairs = parse_qsl(body, keep_blank_values=True)
    fields = dict(pairs)
    assert fields["Kilometrage__I"] == "91000" and fields["IdMission__I"] == ID_MISSION
    assert fields["DateFinTravaux__DA"] == ""
    assert {name: fields[name] for name in ("ReferenceDossier__S", "DateMECVeh__DA", "DateDevis__DA", "DateValDevis__DA")} == {
        "ReferenceDossier__S": "ES00042", "DateMECVeh__DA": "03/02/2015",
        "DateDevis__DA": "09/12/2026", "DateValDevis__DA": "10/12/2026",
    }
    assert set(fields) <= MISSION_FORM_FIELD_NAMES and len(pairs) == len(fields)
    assert "PartResponsabilite" not in body                    # SinAuto's locked field is never sent
    # saved: the reloaded form shows her value; SinAuto's lock is back in place
    assert seen["reloaded"] == {"value": "91000", "served": "91000"}
    assert seen["part_after_save"] == {"value": "0", "disabled": True}
    # the four header fields: filled by the agent through SinAuto's live date mask, read back at
    # review, posted by her Enregistrer, and still there in the form SinAuto reloads after it
    assert seen["masked_at_review"] is True and seen["masked_reloaded"] is True
    assert {k: v["value"] for k, v in seen["headers_at_review"].items()} == HEADER_VALUES
    assert seen["headers_reloaded"] == {k: {"value": v, "served": v} for k, v in HEADER_VALUES.items()}
    assert portal.form["header"] == {f"{k}__{'S' if k == 'ReferenceDossier' else 'DA'}": v
                                     for k, v in HEADER_VALUES.items()} | {"DateFinTravaux__DA": ""}
    # the portal saw the agent's three rows, her one save, and nothing final
    assert len(portal.writes()) == 3
    assert portal.unexpected() == [("POST", ENREGISTRER)]
    assert ("POST", CLOTURER) not in portal.log
    manual = _manual_records(evidence)
    assert ("ALLOW", "HUMAN_SAVE", "POST", "/SinAuto_MCMA/expertise/gestionExpert/expertEnregistrerMission",
            200) in manual
    assert ("DENY", "FINAL_ENDPOINT", "POST", "/SinAuto_MCMA/expertise/gestionExpert/expertCloturerMission",
            None) in manual
    assert {r[1] for r in manual} <= {"HUMAN_SAVE", "MISSION_FORM_READ", "MISSION_SAVED_ROWS_READ",
                                      "FINAL_ENDPOINT", "STATIC"}
    # the agent: busy before READY, not one page call once READY was confirmed
    assert [c for c in calls if c[0] == "agent" and c[2] == "IDLE"]
    assert [c for c in calls if c[0] == "agent" and c[2] != "IDLE"] == []
    assert ("employee", "click", "MANUAL") in calls


async def _edit_row(page, rubrique, ht, taxe):
    """Modifier on a saved row, as the employee does it in SinAuto."""
    await page.click(f'#RapportDetTable tbody tr[data-rubrique="{rubrique}"] a.edit')
    await page.wait_for_selector("#MontantHT")
    await _type_amounts(page, ht, taxe)


async def _type_amounts(page, ht, taxe):
    await page.fill("#MontantHT", ht)
    await page.fill("#Taxe", taxe)
    await page.dispatch_event("#Taxe", "keyup")              # SinAuto's own CalculerMontantTTC()
    await page.click("#RapportDetTable a.save")


def test_after_the_takeover_the_employee_corrects_adds_and_removes_rubriques_and_edits_the_header():
    """In the same window, after "Prendre la main": she corrects the
    agent's rubrique 7, removes rubrique 12, adds rubrique 16, changes
    Kilometrage and clicks Enregistrer herself. SinAuto recalculates the
    summary from her table; the agent sends nothing; Cloturer stays
    blocked."""
    gate = HumanTakeoverGate()
    seen: dict = {}

    async def act(page, gate):
        await _until(lambda: gate.state is TakeoverState.ARMED)
        assert gate.request() is True                         # "Prendre la main"
        await _until(lambda: gate.state is TakeoverState.MANUAL)
        # 1. a rubrique correction: the agent's 900.00 + 180.00 becomes 950.00 + 190.00
        await _edit_row(page, "7", "950.00", "190.00")
        await _until(lambda: any(r["IdRubrique"] == "7" and r["MontantHT"] == "950.0000" for r in portal.saved))
        # 2. a removal
        await _until(lambda: page.evaluate("() => !document.getElementById('MontantHT')"))
        await page.click('#RapportDetTable tbody tr[data-rubrique="12"] a.delete')
        await _until(lambda: all(r["IdRubrique"] != "12" for r in portal.saved))
        # 3. an addition, through Ajouter
        await page.click("a.btn-success")
        await page.wait_for_selector("#IdRubrique")
        await page.select_option("#IdRubrique", "16")
        await _type_amounts(page, "100.00", "20.00")
        await _until(lambda: any(r["IdRubrique"] == "16" for r in portal.saved))
        await _until(lambda: page.evaluate("() => document.getElementById('MontantReparation').value === '2460'"))
        # 4. a header edit, then her Enregistrer
        reloads = portal.log.count(("POST", FORM))
        await page.fill("#Kilometrage", "91000")
        await page.click("#Enregistrer")
        await _until(lambda: portal.log.count(("POST", FORM)) > reloads)
        await _until(lambda: page.evaluate("() => document.getElementById('Kilometrage')"
                                           ".getAttribute('value') === '91000'"))
        seen["part_after_save"] = await page.evaluate(_READ_PART_JS)
        await page.click("#CloturerRapport")                  # a final action: stays blocked
        await asyncio.sleep(1.0)

    calls: list = []
    with _Portal() as portal:
        outcome, evidence, _ = _canary(portal, takeover=gate, employee=_AfterReady(act), page_calls=calls)
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert evidence["takeover"] == "MANUAL"
    # her table, as SinAuto saved it
    assert sorted((r["IdRubrique"], r["MontantHT"], r["Taxe"]) for r in portal.saved) == [
        ("16", "100.0000", "20.0000"), ("2", "1000.0000", "200.0000"), ("7", "950.0000", "190.0000")]
    [update] = portal.update_bodies
    [delete] = portal.delete_bodies
    assert [n for n, _ in parse_qsl(update, keep_blank_values=True)] == UPDATE_FIELDS
    assert [n for n, _ in parse_qsl(delete, keep_blank_values=True)] == DELETE_FIELDS
    assert dict(parse_qsl(update))["IdMission"] == ID_MISSION
    # her Enregistrer: the header edit and the summary SinAuto recalculated from her rows
    [body] = portal.enregistrer_bodies
    fields = dict(parse_qsl(body, keep_blank_values=True))
    assert fields["Kilometrage__I"] == "91000" and fields["IdMission__I"] == ID_MISSION
    assert (fields["MontantReparation__M"], fields["MontantTVA__M"]) == ("2460", "410")
    assert "PartResponsabilite" not in body
    assert seen["part_after_save"] == {"value": "0", "disabled": True}
    # the portal: the agent's three creates, her create, edit, removal and save; nothing final
    assert len(portal.writes()) == 4
    assert portal.unexpected() == [("POST", UPDATE), ("POST", DELETE), ("POST", ENREGISTRER)]
    assert ("POST", CLOTURER) not in portal.log
    manual = _manual_records(evidence)
    for reason, path in (("HUMAN_ROW_UPDATE", UPDATE), ("HUMAN_ROW_DELETE", DELETE), ("HUMAN_ROW_CREATE", SAVE),
                         ("HUMAN_SAVE", ENREGISTRER)):
        assert ("ALLOW", reason, "POST", path, 200) in manual, _why(evidence, portal)
    assert ("DENY", "FINAL_ENDPOINT", "POST", CLOTURER, None) in manual
    assert {r[1] for r in manual} <= {"HUMAN_SAVE", "HUMAN_ROW_CREATE", "HUMAN_ROW_UPDATE", "HUMAN_ROW_DELETE",
                                      "HUMAN_RUBRIQUE_LIST_READ", "MISSION_FORM_READ", "MISSION_SAVED_ROWS_READ",
                                      "FINAL_ENDPOINT", "STATIC"}
    # the agent: not one page call once READY was confirmed
    assert [c for c in calls if c[0] == "agent" and c[2] != "IDLE"] == []


def test_without_the_takeover_the_reviewed_window_cannot_save():
    gate = HumanTakeoverGate()
    done: list = []

    async def act(page, gate):
        await _until(lambda: gate.state is TakeoverState.ARMED)
        await page.click('#RapportDetTable tbody tr[data-rubrique="12"] a.delete')   # no "Prendre la main" first
        await page.fill("#Kilometrage", "91000")
        await page.click("#Enregistrer")
        done.append(True)
        await asyncio.sleep(1.0)

    with _Portal() as portal:
        outcome, evidence, _ = _canary(portal, takeover=gate, employee=_AfterReady(act))
    assert outcome == "READY_FOR_HUMAN_REVIEW", _why(evidence, portal)
    assert evidence["takeover"] is None
    assert portal.enregistrer_bodies == [] and ("POST", ENREGISTRER) not in portal.log
    assert done == [True]                                     # she did click both
    assert portal.delete_bodies == [] and len(portal.saved) == 3
    assert ("POST", DELETE) not in portal.log
    assert [(r["phase"], r["decision"], r["reason"]) for r in evidence["records"]
            if r["path"].endswith("expertEnregistrerMission")] == [("REVIEW", "DENY", "FINAL_ENDPOINT")]


def test_a_failed_run_never_unlocks_its_window():
    """The run aborts after a mutation (a saved amount differs from the
    plan) and holds its window. The employee presses the button from the
    start and clicks Enregistrer in the held window: nothing unlocks."""
    states: list = []
    gate = HumanTakeoverGate(on_change=states.append)
    clicks: list = []

    async def act(page, gate):
        for _ in range(600):
            clicks.append(gate.request())
            if len(portal.saved) >= 2:                        # the mismatched row is saved
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(2.0)                              # the run has aborted and holds the window
        clicks.append(gate.request())
        await page.fill("#Kilometrage", "91000")
        await page.click("#Enregistrer")
        await asyncio.sleep(1.0)

    with _Portal() as portal:
        portal.store_override["7"] = {"MontantHT": "1300.0000"}
        outcome, evidence, _ = _canary(portal, takeover=gate, employee=act)
    assert outcome == "WRITE_ABORTED", _why(evidence, portal)
    assert clicks and not any(clicks)
    assert states in ([], [TakeoverState.IDLE]) and TakeoverState.ARMED not in states
    assert evidence["takeover"] is None
    assert portal.enregistrer_bodies == [] and ("POST", ENREGISTRER) not in portal.log
    assert [(r["phase"], r["decision"]) for r in evidence["records"]
            if r["path"].endswith("expertEnregistrerMission")] == [("ABORTED", "DENY")]
