# Vendored scripts for the isolated Chromium canary fixture

Unmodified copies of the two public libraries the live SinAuto MCMA mission
page loads, so the fixture's date inputs behave as they do live. Test use only;
never served outside the loopback fixture portal.

| File | Library | Live path | License |
|---|---|---|---|
| `jquery-2.1.3.min.js` | jQuery 2.1.3 | `/SinAuto_MCMA/public/plugins/jquery/jquery.min.js` | MIT (jquery.org/license) |
| `jquery.maskedinput-1.4.1.min.js` | jQuery Masked Input 1.4.1 (Josh Bush) | `/SinAuto_MCMA/public/plugins/maskedinput/jquery.maskedinput.min.js` | MIT |

Live, the mission fragment calls `FormElements.init()`, whose
`maskInputHandler` runs `$('.input-mask-date').mask('99/99/9999')`; the live
index loads maskedinput after `jquery.mask.js`, so this plugin owns `$.fn.mask`.
Taken from a browser capture (2026-12-28) and checked to contain no portal data.
