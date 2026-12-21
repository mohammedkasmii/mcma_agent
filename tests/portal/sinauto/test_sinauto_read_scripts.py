"""The reader's two in-page scripts, executed as real JavaScript.

The Playwright replay recognizes each script and performs what it does;
this file checks that the JavaScript actually does that. Node runs each
script against a recording fetch() stub (and a minimal DOMParser for the
form script), with no network at all. Skipped when Node is not
installed."""

import json
import shutil
import subprocess

import pytest

from mcma.portal.sinauto_mission_read import FORM_FIELDS, FORM_JS, SEARCH_JS

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

_HARNESS = r"""
const calls = [];
globalThis.fetch = async (url, init) => {
  calls.push({url, method: init.method, headers: init.headers, body: init.body ?? null,
              credentials: init.credentials, redirect: init.redirect});
  return {status: 200, redirected: false, url, text: async () => RESPONSE_TEXT};
};
class FakeEl {
  constructor(tag, value, text) { this.tagName = tag.toUpperCase(); this.value = value; this.textContent = text; }
}
globalThis.DOMParser = class {
  parseFromString(text, type) {
    if (type !== 'text/html') throw new Error('wrong type');
    return {querySelectorAll: (sel) => (ELEMENTS[sel] || []).map(([t, v, x]) => new FakeEl(t, v, x))};
  }
};
const script = SCRIPT;
script(ARG).then((result) => {
  process.stdout.write(JSON.stringify({result, calls}));
}).catch((err) => { process.stdout.write(JSON.stringify({error: String(err)})); process.exitCode = 1; });
"""


def _run(script, arg, *, response_text="", elements=None):
    source = (_HARNESS.replace("RESPONSE_TEXT", json.dumps(response_text))
              .replace("ELEMENTS", json.dumps(elements or {}))
              .replace("SCRIPT", script)
              .replace("ARG", json.dumps(arg)))
    done = subprocess.run([NODE, "-"], input=source, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr or done.stdout
    return json.loads(done.stdout)


def test_the_search_script_sends_the_captured_request():
    url = "https://sinauto.mamda-mcma.ma/SinAuto_MCMA/expertise/FrontExpert/listeMissions"
    fields = [["ReferenceCie", ""], ["TypeMission", ""], ["Modereparation", ""], ["Matricule", "12345"]]
    out = _run(SEARCH_JS, [url, fields], response_text='{"aaData": []}')
    [call] = out["calls"]
    assert call["url"] == url and call["method"] == "POST"
    assert call["body"] == "ReferenceCie=&TypeMission=&Modereparation=&Matricule=12345"
    assert call["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert call["headers"]["Content-Type"].startswith("application/x-www-form-urlencoded")
    assert call["credentials"] == "same-origin" and call["redirect"] == "follow"
    assert out["result"] == {"status": 200, "redirected": False, "url": url, "text": '{"aaData": []}'}


def test_the_search_script_encodes_values_rather_than_splicing_them():
    url = "https://sinauto.mamda-mcma.ma/x"
    out = _run(SEARCH_JS, [url, [["Matricule", "1&Evil=1"]]])
    assert out["calls"][0]["body"] == "Matricule=1%26Evil%3D1"


def test_the_form_script_posts_an_empty_xhr_and_reads_each_field_once():
    url = "https://sinauto.mamda-mcma.ma/SinAuto_MCMA/expertise/gestionExpert/getMission/idMission/22"
    fields = [[name, selector] for name, selector in FORM_FIELDS.items()]
    elements = {
        "#IdSinistre__I": [["input", "11", ""]],
        "#IdMission": [["input", "22", ""]],
        "#ReferenceMission__S": [["span", None, "MCM1   "]],
        "#MatriculeVeh": [["input", "12345-H-06", ""], ["input", "dup", ""]],
    }
    out = _run(FORM_JS, [url, fields], response_text="<form></form>", elements=elements)
    [call] = out["calls"]
    assert call["method"] == "POST" and call["body"] is None
    assert call["headers"] == {"X-Requested-With": "XMLHttpRequest", "Accept": "text/html, */*; q=0.01"}
    result = out["result"]
    assert result["counts"] == {"id_sinistre": 1, "id_mission": 1, "reference_mission": 1, "matricule": 2}
    assert result["values"] == {"id_sinistre": "11", "id_mission": "22", "reference_mission": "MCM1   ",
                                "matricule": None}
