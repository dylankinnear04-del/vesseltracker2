/* The briefing's "This week" update as a GitHub issue (title + Markdown body), for the weekly email.
 *
 *   python scripts/weekly_report.py > report.json      (adds today's ISA contract areas, then runs this)
 *   node scripts/weekly_report.js - < blob.json        (console data on stdin, or a prebuilt file path)
 *
 * Runs the console's own engine (views/seatrace/engine.js) on prebuilt console data, so tiers and places match
 * what the website shows. Prints {"title": ..., "body": ...}; body is empty when nothing happened that week. */
'use strict';
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const SITE = 'https://vesseltracker-v2.streamlit.app';
const file = process.argv[2] || path.join(__dirname, '..', 'prebuilt', 'all_30d.json.gz');
const raw = file === '-' ? fs.readFileSync(0) : fs.readFileSync(file);
const doc = JSON.parse((file.endsWith('.gz') ? zlib.gunzipSync(raw) : raw).toString('utf8'));
const blob = doc.blob || doc;

global.document = { getElementById: () => ({ textContent: JSON.stringify(blob) }) };
const src = fs.readFileSync(path.join(__dirname, '..', 'views', 'seatrace', 'engine.js'), 'utf8');
const ENGINE = new Function(src + '\nreturn ENGINE;')();
const E = ENGINE, D = E.build(), DAY = E.DAY, H = E.H;
const V = D.byId;

const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const fD = (t) => { const d = new Date(t); return String(d.getUTCDate()).padStart(2, '0') + ' ' + MON[d.getUTCMonth()]; };
const tc = (s) => String(s || '').toLowerCase().replace(/\b([a-z])/g, (m) => m.toUpperCase()).replace(/^Chinacoastguard ?(\d+)/, 'China Coast Guard $1');
const pl = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
const eezName = (e) => { const m = /^Overlapping claim [^:]*: (.*)$/.exec(e.eez.name); return m ? 'area claimed by ' + m[1].split(' / ').join(' and ') : e.eez.name.replace(' Exclusive Economic Zone', ' EEZ'); };

function where(e) {          /* same order as the briefing (ui.js wherePhrase) */
  const sf = E.seafloorOn(e), v = V[e.vessel];
  if (e.zone) return 'inside the ' + e.zone.contractor + ' ISA contract area';
  if (sf && sf.kind === 'vent') return 'at the ' + sf.vent + ' vent field (' + sf.vent_region + ')';
  if (e.mntKm < 300) return Math.round(e.mntKm) + ' km from Minamitorishima';
  if (e.eez && v && e.eez.sov.indexOf(v.country) < 0) return 'inside the ' + eezName(e);
  if (sf) return sf.kind === 'ridge' ? 'on a mid-ocean ridge' : 'on a seamount';
  return e.eez ? 'in the ' + eezName(e) : 'on the high seas';
}

const X = E.EXTRAS || {}, DISC = X.discovered || {}, DS = X.discovery || {};
const from = E.AS_OF - 7 * DAY, RANK = { P1: 0, P2: 1, P3: 2, P4: 3 };
const evW = D.events.filter((e) => e.t1 >= from).sort((a, b) => RANK[a.tier] - RANK[b.tier] || b.priScore - a.priScore);
const hi = evW.filter((e) => e.tier === 'P1' || e.tier === 'P2');
const started = evW.filter((e) => e.t0 >= from).length;
const ships = new Set(evW.map((e) => e.vessel)).size;
const isNew = (x) => x && x.status === 'discovered' && (DS.sweepDate ? x.firstSeen === DS.sweepDate : x.firstSeen && Date.parse(x.firstSeen) >= from - DAY);
const cand = D.vessels.filter((v) => isNew(DISC[v.id]));
const deep = cand.filter((v) => !DISC[v.id].shelf).sort((a, b) => (DISC[b.id].score || 0) - (DISC[a.id].score || 0));
const shelf = cand.length - deep.length;

const title = 'This week: ' + (hi.length ? pl(hi.length, 'P1/P2 detection') : pl(evW.length, 'detection') + ', none urgent') +
  (deep.length ? ', ' + pl(deep.length, 'new candidate vessel') : '') + ' (week to ' + fD(E.AS_OF) + ')';
const L = [];
L.push('**' + pl(evW.length, 'detection') + '** ran in the 7 days to ' + fD(E.AS_OF) + ' (' + started + ' new), by ' + pl(ships, 'ship') + '.');
if (hi.length) {
  L.push('', '### P1 / P2 detections', '');
  hi.forEach((e) => L.push('- **' + e.tier + ' · ' + tc(V[e.vessel].name) + '** (' + (V[e.vessel].country || '?') + '): ' +
    E.MODEL[e.model].short.toLowerCase() + ' ' + where(e) + ', ' + fD(e.t0) + (e.t1 >= E.AS_OF - H ? ' (still running)' : '') +
    ', priority ' + e.priScore.toFixed(2)));
} else L.push('', 'None is P1 or P2.');
if (deep.length) {
  L.push('', '### New candidate vessels' + (DS.sweepDate ? ' (sweep of ' + DS.sweepDate + ')' : ''), '');
  deep.forEach((v) => { const x = DISC[v.id]; L.push('- **' + tc(v.name) + '** (' + (v.country || '?') + ', MMSI ' + (x.mmsi || v.mmsi || '?') + '): ' + x.why); });
  L.push('', 'Review them under **Candidate vessels** in the ship menu.');
} else if (DS.sweepDate) L.push('', 'The last sweep (' + DS.sweepDate + ') added no new deep-sea candidates.');
if (shelf) L.push('', pl(shelf, 'near-shore ship') + ' (placer or phosphorite areas) went to **Near-shore mining**.');
L.push('', '---', '[Open the console](' + SITE + ') · Briefing → step 2 has the map view. ' +
  'Opened automatically after the weekly ship discovery; close it when read.');

const empty = !evW.length && !cand.length;
process.stdout.write(JSON.stringify({ title, body: empty ? '' : L.join('\n') }));
