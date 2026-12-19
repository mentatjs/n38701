/* Front-end regression tests.
 *
 * These cover one class of bug that is invisible to the Python suite and was
 * live in the dashboard: Plotly keeps its state as properties on the graph
 * element, so replacing a plot's innerHTML by hand leaves a div that still
 * claims to hold a chart.  The next Plotly.react then tries to update nodes
 * that are gone and throws; with no catch on the loader the rejection is
 * swallowed and the panel sits on "Loading..." forever.
 *
 *     node --test tests/
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const SRC = fs.readFileSync(path.join(ROOT, 'app/static/app.js'), 'utf8');

/* A stand-in for Plotly that reproduces the real failure mode. */
function makePlotly(log = []) {
    return {
        purge(gd) { log.push('purge'); delete gd._fullLayout; delete gd.data; gd.innerHTML = ''; },
        react(gd) {
            if (gd._fullLayout && !gd.innerHTML.includes('plotly-graph')) {
                throw new TypeError("Cannot read properties of undefined (reading 'nodeName')");
            }
            gd._fullLayout = {}; gd.data = [];
            gd.innerHTML = '<div class="plotly-graph"></div>';
        },
    };
}

function load(Plotly) {
    const helpers = SRC.slice(SRC.indexOf('function plotMessage('), SRC.indexOf('const PLOT_CFG ='));
    return new Function('Plotly', 'esc', 'console',
        `${helpers}; return { plotMessage, panel, busy, minOf, maxOf };`,
    )(Plotly, String, { ...console, error() {} });   // failures are expected here
}

function div() {
    const d = { innerHTML: '', classes: new Set() };
    d.classList = { toggle: (c, on) => (on ? d.classes.add(c) : d.classes.delete(c)) };
    return d;
}

test('replacing a plot\'s innerHTML by hand breaks the next react', () => {
    const Plotly = makePlotly();
    const gd = div();
    Plotly.react(gd);
    gd.innerHTML = '<div class="loading">Loading</div>';
    assert.throws(() => Plotly.react(gd), TypeError);
});

test('plotMessage purges first, so the next react succeeds', () => {
    const log = [];
    const Plotly = makePlotly(log);
    const { plotMessage } = load(Plotly);
    const gd = div();
    Plotly.react(gd);
    plotMessage(gd, '<div class="empty">nothing here</div>');
    assert.equal(log.filter((c) => c === 'purge').length, 1);
    assert.doesNotThrow(() => Plotly.react(gd));
});

test('plotMessage leaves a never-plotted div alone', () => {
    const log = [];
    const { plotMessage } = load(makePlotly(log));
    const gd = div();
    plotMessage(gd, 'hello');
    assert.deepEqual(log, []);
    assert.equal(gd.innerHTML, 'hello');
});

test('panel marks the node busy while loading and clears it after', async () => {
    const { panel } = load(makePlotly());
    const node = div();
    let sawBusy = false;
    await panel(node, async () => { sawBusy = node.classes.has('busy'); });
    assert.ok(sawBusy, 'node should be busy during the fetch');
    assert.ok(!node.classes.has('busy'), 'busy must be cleared afterwards');
});

test('panel surfaces a failure instead of leaving the node spinning', async () => {
    const { panel } = load(makePlotly());
    const node = div();
    let message = null;
    await panel(node, async () => { throw new Error('boom'); }, (m) => { message = m; });
    assert.match(message, /boom/);
    assert.ok(!node.classes.has('busy'));
});

test('panel without a handler writes the failure into the purged plot', async () => {
    const Plotly = makePlotly();
    const { panel } = load(Plotly);
    const node = div();
    Plotly.react(node);
    await panel(node, async () => { throw new Error('nope'); });
    assert.match(node.innerHTML, /nope/);
    assert.doesNotThrow(() => Plotly.react(node));
});

test('minOf and maxOf handle arrays that break the spread operator', () => {
    const { minOf, maxOf } = load(makePlotly());
    const big = Array.from({ length: 300000 }, (_, i) => i % 977);
    assert.equal(minOf(big), 0);
    assert.equal(maxOf(big), 976);
    assert.throws(() => Math.min(...big), RangeError);   // why these exist
});

test('no plot container is written to without a purge', () => {
    const offenders = SRC.split('\n')
        .map((line, i) => [i + 1, line])
        .filter(([, line]) =>
            /el\('(plot|scat|fl-distplot|fl-scat|fl-mscat)'\)\.innerHTML/.test(line));
    assert.deepEqual(offenders, [],
        'use plotMessage() so Plotly state is purged before the contents change');
});

test('every el() id referenced exists in a template', () => {
    const html = fs.readFileSync(path.join(ROOT, 'app/static/index.html'), 'utf8');
    const ids = [...new Set([...SRC.matchAll(/\bel\('([a-z0-9-]+)'\)/g)].map((m) => m[1]))];
    const missing = ids.filter((id) => !SRC.includes(`id="${id}"`) && !html.includes(`id="${id}"`));
    assert.deepEqual(missing, []);
});

test('rescale keeps shape: z-score is mean 0 sd 1, min-max lands in 0..1', () => {
    const body = SRC.slice(SRC.indexOf('function rescale('), SRC.indexOf('function drawNormalized('));
    const rescale = new Function('n1', `${body}; return rescale;`)((v) => String(v));
    const y = [10, 20, 30, 40, 50, null];

    const z = rescale(y, 'z').out.filter((v) => v !== null);
    const mean = z.reduce((a, b) => a + b, 0) / z.length;
    const sd = Math.sqrt(z.reduce((a, b) => a + b * b, 0) / (z.length - 1));
    assert.ok(Math.abs(mean) < 1e-12);
    assert.ok(Math.abs(sd - 1) < 1e-12);

    const mm = rescale(y, 'minmax').out;
    assert.deepEqual(mm, [0, 0.25, 0.5, 0.75, 1, null]);
    assert.deepEqual(rescale([5, 5, 5], 'z').out, [0, 0, 0]);
    assert.deepEqual(rescale([null, null], 'z').out, [null, null]);
});

const ADS = fs.readFileSync(path.join(ROOT, 'app/static/ads.js'), 'utf8');

test('AD next-due text escapes messages and shows overdue hours and days', () => {
    const esc = (s) => String(s ?? '').replace(/</g, '&lt;');
    const { adNextDue, adRecurring } = new Function('esc', `${ADS}; return { adNextDue, adRecurring };`)(esc);
    const due = adNextDue({ due_date: '2026-01-01', days_left: -3, due_tach: 1700, hours_left: 12.5 });
    assert.match(due, /3 days ago/);
    assert.match(due, /12\.5 h left/);
    assert.ok(!adNextDue({ status: 'no_record', message: '<img>' }).includes('<img>'));
    assert.equal(adRecurring({ type: 'recurring', hours: 2000, months: 84 }), 'Every 2,000 h or 7 years');
    assert.equal(adRecurring({ type: 'recurring', months: 12 }), 'Every 12 months');
});

test('every AD status the server can send has a label', () => {
    const py = fs.readFileSync(path.join(ROOT, 'app/ads.py'), 'utf8');
    const rank = py.slice(py.indexOf('RANK = {'), py.indexOf('ALERTING'));
    for (const [, s] of rank.matchAll(/"([a-z_]+)":/g)) assert.ok(ADS.includes(`    ${s}:`), s);
});

test('printed AD rows never present a missing record as compliance', () => {
    const esc = (s) => String(s ?? '').replace(/</g, '&lt;');
    const { adPrintRow, adSetOffset } = new Function('esc', `${ADS}; return { adPrintRow, adSetOffset };`)(esc);
    adSetOffset([{ kind: 'airframe', ref_hours: 7778.4, ref_tach: 1633.7 }]);
    const ad = { ad_number: '1-1-1', subject: 'S', read: true, applicability_source: 'reading', reason: 'Other serials.' };
    const one = { type: 'one_time', title: 'T', deadline: 'Within 50 h' };

    assert.match(adPrintRow(ad, { ...one, status: 'no_record' }), /No record/);
    assert.match(adPrintRow(ad, { ...one, status: 'verify' }), /applicability not checked/);
    assert.match(adPrintRow(ad, { ...one, status: 'not_applicable' }), /Not applicable\.<\/strong> Other serials/);

    const last = { date: '2001-01-01', tach: -144.7, tach_source: 'total time', method: '<b>', logbook_ref: 'p. 3' };
    const row = adPrintRow(ad, { ...one, status: 'complied', last });
    assert.match(row, /6,000\.0 h airframe total/);
    assert.match(row, /p\. 3/);
    assert.ok(!row.includes('<b>'));
    assert.match(adPrintRow(ad, { type: 'recurring', hours: 100, title: 'T', status: 'overdue', last,
        due_tach: -44.7, hours_left: -1700 }), /6,100\.0 h airframe total[\s\S]*OVERDUE/);
});
