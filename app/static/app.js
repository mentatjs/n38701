/* N38701 engine monitor.
   Hash-routed SPA over the FastAPI endpoints in app/api.py.

   Charting rule that shapes the whole explorer: no dual-axis plots.  Engine
   data spans RPM (~2500), inHg (~35), degrees F (~1600) and psi (~45); putting
   two of those on one frame invents relationships that are not in the data.
   Selected channels are therefore grouped by unit into stacked panels that
   share one x-axis, one crosshair and one tooltip. */

const PALETTE = ['--s1', '--s2', '--s3', '--s4', '--s5', '--s6', '--s7', '--s8'];
const MAX_PER_PANEL = 8;   // the palette has eight slots and is never cycled

/* Channels share a panel when they share a scale.  CHT and EGT are both in
   degrees F but live two hundred degrees apart, so they get their own panels
   rather than being squeezed onto one axis. */
const panelOf = (p) => (p.group === 'cht' || p.group === 'egt') ? p.group : (p.unit || '\u2014');
const panelTitle = (key) => ({ cht: '\u00B0F (CHT)', egt: '\u00B0F (EGT / TIT)' }[key] || key);
const SEV_ICON = { warning: '▲', caution: '●', info: '○' };
const SEV_RANK = { warning: 0, caution: 1, info: 2 };

const css = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
function alpha(varName, a) {
    const h = css(varName).replace('#', '');
    const v = h.length === 3 ? h.split('').map((c) => c + c).join('') : h;
    const [r, g, b] = [0, 2, 4].map((i) => parseInt(v.slice(i, i + 2), 16));
    return `rgba(${r},${g},${b},${a})`;
}
const el = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

let META = null;
let COLOR_OF = {};        // param key -> palette slot.  Colour follows the
                          // channel, so filtering a series never repaints the
                          // ones that remain.

/* ------------------------------------------------------------------ utils */
async function api(path) {
    const r = await fetch(path);
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
}

const n0 = (v) => v == null ? '—' : Math.round(v).toLocaleString();
const n1 = (v) => v == null ? '—' : v.toFixed(1);
const n2 = (v) => v == null ? '—' : v.toFixed(2);

function hms(sec) {
    if (sec == null || !isFinite(sec)) return '—';
    const s = Math.max(0, Math.round(sec));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return h ? `${h}h ${String(m).padStart(2, '0')}m` : `${m}m ${String(s % 60).padStart(2, '0')}s`;
}
function clock(sec) {
    const s = Math.max(0, Math.round(sec));
    return [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60]
        .map((v, i) => i ? String(v).padStart(2, '0') : v).join(':');
}
const dateOf = (ts) => ts ? ts.slice(0, 10) : '—';
const dtOf = (ts) => ts ? ts.slice(0, 16).replace('T', ' ') : '—';

function badge(sev, text) {
    if (!sev) return `<span class="badge ok"><span class="dot"></span>clean</span>`;
    return `<span class="badge ${sev}"><span class="dot"></span>` +
        `<span class="sev-ico">${SEV_ICON[sev]}</span>${esc(text ?? sev)}</span>`;
}
function tile(k, v, unit, d, warn) {
    return `<div class="tile${warn ? ' warn' : ''}"><div class="k">${esc(k)}</div>
        <div class="v">${v}${unit ? `<span class="u">${esc(unit)}</span>` : ''}</div>
        ${d ? `<div class="d">${d}</div>` : ''}</div>`;
}

/* --------------------------------------------------------------- plotting */
function plotTheme() {
    return {
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        font: { family: css('--font') || 'system-ui, sans-serif',
                size: 11, color: css('--ink-2') },
        margin: { l: 58, r: 18, t: 10, b: 38 },
        hoverlabel: {
            bgcolor: css('--raised'), bordercolor: css('--hairline'),
            font: { color: css('--ink-1'), size: 12, family: css('--font') },
        },
        showlegend: false,
    };
}
const axisTheme = () => ({
    gridcolor: css('--grid'), zerolinecolor: css('--axis'),
    linecolor: css('--axis'), tickcolor: css('--axis'),
    tickfont: { color: css('--ink-3'), size: 10 },
    automargin: true,
});
/* Plotly stores its state as properties on the element itself, so writing
   innerHTML over a chart leaves a div that still claims to hold a plot.  The
   next Plotly.react then tries to update nodes that no longer exist, throws,
   and the panel is stuck on whatever message was written.  Anything that
   replaces a plot's contents must purge it first. */
function plotMessage(node, html) {
    if (node._fullLayout || node.data) Plotly.purge(node);
    node.innerHTML = html;
}

/* Refetching holds the previous render at reduced opacity instead of swapping
   in a skeleton, so the panel keeps its size and does not flash. */
function busy(node, on) { node.classList.toggle('busy', !!on); }

/* Math.min(...arr) passes every element as an argument and blows the stack on
   a long series; these take the same arrays safely. */
const minOf = (a) => a.reduce((m, v) => (v < m ? v : m), Infinity);
const maxOf = (a) => a.reduce((m, v) => (v > m ? v : m), -Infinity);

/* Runs a panel's fetch with a loading state and a visible failure, so a
   rejected promise can never leave a panel spinning. */
async function panel(node, fn, onFail) {
    busy(node, true);
    try {
        await fn();
    } catch (e) {
        console.error(e);
        (onFail || ((msg) => plotMessage(node, `<div class="empty">${msg}</div>`)))(
            `Could not load this panel: ${esc(e.message)}`);
    } finally {
        busy(node, false);
    }
}

const PLOT_CFG = {
    displaylogo: false, responsive: true,
    modeBarButtonsToRemove: ['select2d', 'lasso2d', 'autoScale2d', 'toggleSpikelines'],
};

/* --------------------------------------------------------------- routing */
const ROUTES = [
    [/^\/?$/, viewDashboard, 'dash'],
    [/^\/flights$/, viewFlights, 'flights'],
    [/^\/flight\/(\d+)$/, viewFlight, 'flights'],
    [/^\/trends$/, viewTrends, 'trends'],
    [/^\/fleet$/, viewFleet, 'fleet'],
    [/^\/events$/, viewEvents, 'events'],
    [/^\/ads$/, viewAds, 'ads'],
    [/^\/ads\/([^/]+)$/, viewAd, 'ads'],
    [/^\/ads-setup$/, viewAdSetup, 'ads'],
    [/^\/ads-print$/, viewAdPrint, 'ads'],
    [/^\/quality$/, viewQuality, 'quality'],
];

async function route() {
    const hash = location.hash.replace(/^#/, '') || '/';
    const [path] = hash.split('?');
    const root = el('view');
    for (const [re, fn, tab] of ROUTES) {
        const m = path.match(re);
        if (!m) continue;
        document.querySelectorAll('nav.tabs a').forEach(
            (a) => a.classList.toggle('on', a.dataset.tab === tab));
        root.innerHTML = '<div class="loading">Loading…</div>';
        try { await fn(root, ...m.slice(1)); }
        catch (e) {
            root.innerHTML = `<div class="card"><h2>Something went wrong</h2>
                <p class="note">${esc(e.message)}</p></div>`;
            console.error(e);
        }
        return;
    }
    root.innerHTML = '<div class="empty">No such page.</div>';
}

/* ------------------------------------------------------------- dashboard */
async function viewDashboard(root) {
    const [d, ads] = await Promise.all([api('/api/overview'), adBanner()]);
    const k = d.kpis;
    const worstFleet = d.fleet_events.filter((e) => e.severity === 'warning').length;

    root.innerHTML = `
      <div class="stack">
        ${ads}
        <div class="tiles">
          ${tile('Recordings', n0(k.flights), '', `${n0(k.airborne)} flights, ${n0(k.ground_only)} ground only`)}
          ${tile('Engine time logged', n1(k.engine_hours), 'h', `Hobbs ${n1(k.hobbs_span[0])} → ${n1(k.hobbs_span[1])}`)}
          ${tile('Samples', (k.samples / 1e6).toFixed(2), 'M', `${dateOf(k.first)} – ${dateOf(k.last)}`)}
          ${tile('Fuel burned', n0(k.fuel_gal), 'gal', k.mean_gph ? `${n1(k.mean_gph)} gph average in flight` : '')}
          ${tile('Warnings', n0(k.warnings), '', `across ${n0(k.flights_with_warning)} recordings`, k.warnings > 0)}
          ${tile('Cautions', n0(k.cautions), '', 'limit, probe and logging findings')}
        </div>

        ${d.fleet_events.length ? `<div class="banner">
            <strong>${d.fleet_events.length} record-keeping findings</strong> across the fleet
            &mdash; ${worstFleet ? `${worstFleet} need attention. ` : ''}
            <a href="#/quality">See all</a>.
          </div>` : ''}

        <div class="grid cols-2">
          <div class="card"><h2>Engine hours logged per month</h2>
            <p class="note">Recorded running time, from the RPM channel &mdash; not Hobbs.</p>
            <div id="p-hours" class="plot" style="height:260px"></div></div>
          <div class="card"><h2>Recordings per month</h2>
            <p class="note">Every power-up writes a file, so ground checks are counted too.</p>
            <div id="p-count" class="plot" style="height:260px"></div></div>
        </div>

        <div class="card"><h2>Activity</h2>
          <p class="note">One cell per day, shaded by engine hours. A red ring marks a day with a warning-level finding.</p>
          <div id="cal"></div></div>

        <div class="grid cols-2">
          <div class="card"><h2>Findings by channel</h2>
            <p class="note">Which sensors and limits account for the discrepancies.</p>
            <div id="p-param" class="plot" style="height:340px"></div></div>
          <div class="card"><h2>Findings by type</h2>
            <div class="tablewrap" style="max-height:340px;overflow-y:auto">
              <table class="data"><thead><tr>
                <th>Type</th><th>Category</th><th>Severity</th><th class="num">Count</th>
              </tr></thead><tbody>${
                d.events_by_kind.map((e) => `<tr class="eventrow ${e.severity}">
                  <td><a href="#/events?kind=${encodeURIComponent(e.kind)}">${esc(e.kind.replace(/_/g, ' '))}</a></td>
                  <td class="muted">${esc(e.category)}</td>
                  <td>${badge(e.severity)}</td><td class="num">${n0(e.n)}</td></tr>`).join('')
              }</tbody></table></div></div>
        </div>

        <div class="card"><h2>Recent recordings</h2>
          <div class="tablewrap"><div id="recent"></div></div>
          <p class="note" style="margin-top:10px"><a href="#/flights">All ${n0(k.flights)} recordings →</a></p>
        </div>
      </div>`;

    const months = d.by_month.map((m) => m.m);
    barPlot('p-hours', months, d.by_month.map((m) => m.hours), 'Hours', '--s1', 1);
    barPlot('p-count', months, d.by_month.map((m) => m.flights), 'Recordings', '--s1', 0);
    renderCalendar(el('cal'), d.calendar);
    paramFindingsPlot('p-param', d.events_by_param);

    const recent = await api('/api/flights?limit=12');
    el('recent').innerHTML = flightTable(recent);
    wireFlightRows(el('recent'));
}

function barPlot(id, x, y, name, colorVar, dp) {
    Plotly.newPlot(el(id), [{
        type: 'bar', x, y, name,
        marker: { color: css(colorVar), line: { width: 0 } },
        hovertemplate: `%{x}<br><b>%{y:.${dp}f}</b> ${name.toLowerCase()}<extra></extra>`,
    }], {
        ...plotTheme(),
        bargap: 0.35,
        xaxis: { ...axisTheme(), showgrid: false, type: 'category', nticks: 12 },
        yaxis: { ...axisTheme(), title: { text: name, font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);
}

function paramFindingsPlot(id, byParam) {
    const total = {};
    byParam.forEach((r) => { total[r.param] = (total[r.param] || 0) + r.n; });
    const keys = Object.keys(total).sort((a, b) => total[a] - total[b]).slice(-14);
    const label = (k) => (META.params.find((p) => p.key === k) || {}).label || k;
    // One measure, one hue - a value-ramp here would double-encode bar length.
    Plotly.newPlot(el(id), [{
        type: 'bar', orientation: 'h',
        y: keys.map(label), x: keys.map((k) => total[k]),
        marker: { color: css('--s1'), line: { width: 0 } },
        text: keys.map((k) => total[k].toLocaleString()),
        textposition: 'outside', outsidetextfont: { color: css('--ink-3'), size: 10 },
        cliponaxis: false,
        hovertemplate: '%{y}<br><b>%{x}</b> findings<extra></extra>',
    }], {
        ...plotTheme(),
        margin: { l: 150, r: 52, t: 6, b: 34 },
        bargap: 0.3,
        xaxis: { ...axisTheme(), title: { text: 'Findings', font: { size: 10, color: css('--ink-3') } } },
        yaxis: { ...axisTheme(), showgrid: false, automargin: true },
    }, PLOT_CFG);
}

function renderCalendar(node, days) {
    const byDate = Object.fromEntries(days.map((d) => [d.d, d]));
    const years = [...new Set(days.map((d) => d.d.slice(0, 4)))].sort();
    const maxH = Math.max(...days.map((d) => d.hours), 0.1);
    const lvl = (h) => h <= 0 ? 0 : Math.min(5, 1 + Math.floor((h / maxH) * 4.999));

    node.innerHTML = `<div class="cal">${years.map((y) => {
        const start = new Date(`${y}-01-01T00:00:00`);
        const end = new Date(`${y}-12-31T00:00:00`);
        const cells = [];
        for (let i = 0; i < start.getDay(); i++) cells.push('<div class="day" style="visibility:hidden"></div>');
        for (let dt = new Date(start); dt <= end; dt.setDate(dt.getDate() + 1)) {
            const key = `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`;
            const rec = byDate[key];
            const h = rec ? rec.hours : 0;
            const title = rec
                ? `${key}: ${h.toFixed(1)} h over ${rec.flights} recording(s)` +
                  (rec.warnings ? `, ${rec.warnings} warning(s)` : '')
                : `${key}: no recording`;
            cells.push(`<div class="day${rec && rec.warnings ? ' warn' : ''}" data-lvl="${lvl(h)}" title="${title}"></div>`);
        }
        return `<div class="yr"><div class="yrlabel">${y}</div>
                  <div class="weeks">${cells.join('')}</div></div>`;
    }).join('')}</div>
    <div class="callegend"><span>Less</span>
      ${[0, 1, 2, 3, 4, 5].map((l) => `<span class="day" data-lvl="${l}"></span>`).join('')}
      <span>More</span>
      <span style="margin-left:14px"><span class="day warn" data-lvl="2"></span></span>
      <span>day with a warning</span></div>`;
}

/* ---------------------------------------------------------------- flights */
function flightTable(rows) {
    if (!rows.length) return '<div class="empty">No recordings match these filters.</div>';
    const head = [
        ['flight_number', 'Flight', 'num'], ['local_start', 'Local start', ''],
        ['flight_status', 'Type', ''], ['engine_run_s', 'Engine time', 'num'],
        ['hobbs_start', 'Hobbs', 'num'], ['max_cht_h', 'Max CHT', 'num'],
        ['max_turbo_inlet_t', 'Max TIT', 'num'], ['min_oil_press', 'Min oil P', 'num'],
        ['fuel_used_gal', 'Fuel', 'num'], ['n_events', 'Findings', 'num'],
    ];
    return `<table class="data"><thead><tr>
        ${head.map(([k, t, c]) => `<th class="sortable ${c}" data-sort="${k}">${t}</th>`).join('')}
        <th>Status</th></tr></thead><tbody>
        ${rows.map((f) => `<tr class="clickable" data-flight="${f.flight_number}">
          <td class="num"><strong>${f.flight_number}</strong></td>
          <td>${dtOf(f.local_start)}</td>
          <td class="muted">${esc((f.flight_status || '').replace(/_/g, ' '))}</td>
          <td class="num">${hms(f.engine_run_s)}</td>
          <td class="num">${n2(f.hobbs_start)}</td>
          <td class="num">${n0(f.max_cht_h)}</td>
          <td class="num">${n0(f.max_turbo_inlet_t)}</td>
          <td class="num">${n0(f.min_oil_press)}</td>
          <td class="num">${n1(f.fuel_used_gal)}</td>
          <td class="num">${n0(f.n_events)}</td>
          <td>${badge(f.worst_severity, f.worst_severity ? `${f.n_warning || 0}W / ${f.n_caution || 0}C` : null)}</td>
        </tr>`).join('')}</tbody></table>`;
}

function wireFlightRows(scope) {
    scope.querySelectorAll('tr[data-flight]').forEach((tr) => {
        tr.onclick = () => { location.hash = `#/flight/${tr.dataset.flight}`; };
    });
}

async function viewFlights(root) {
    root.innerHTML = `
      <div class="filters">
        <div class="field"><label for="f-status">Recording type</label>
          <select id="f-status">
            <option value="all">All</option><option value="flight">Flight</option>
            <option value="engine_on_only">Engine on only</option>
            <option value="power_on_only">Power on only</option></select></div>
        <div class="field"><label for="f-sev">Findings</label>
          <select id="f-sev"><option value="all">Any</option>
            <option value="caution">Caution or worse</option>
            <option value="warning">Warnings only</option></select></div>
        <div class="field"><label for="f-q">Search</label>
          <input id="f-q" type="search" placeholder="flight number or date" size="20"></div>
        <div class="spacer small muted" id="f-count"></div>
      </div>
      <div class="card"><div class="tablewrap" id="f-table"></div></div>`;

    let rows = [], sortKey = 'flight_number', sortDir = -1;

    const render = () => {
        const sorted = [...rows].sort((a, b) => {
            const x = a[sortKey], y = b[sortKey];
            if (x == null) return 1;
            if (y == null) return -1;
            return (x > y ? 1 : x < y ? -1 : 0) * sortDir;
        });
        el('f-table').innerHTML = flightTable(sorted);
        wireFlightRows(el('f-table'));
        el('f-count').textContent = `${rows.length} recording${rows.length === 1 ? '' : 's'}`;
        el('f-table').querySelectorAll('th.sortable').forEach((th) => {
            th.onclick = () => {
                const k = th.dataset.sort;
                sortDir = (k === sortKey) ? -sortDir : -1;
                sortKey = k;
                render();
            };
        });
    };

    const load = async () => {
        const p = new URLSearchParams({
            status: el('f-status').value, severity: el('f-sev').value, q: el('f-q').value,
        });
        el('f-table').innerHTML = '<div class="loading">Loading…</div>';
        rows = await api(`/api/flights?${p}`);
        render();
    };
    ['f-status', 'f-sev'].forEach((id) => el(id).onchange = load);
    let deb;
    el('f-q').oninput = () => { clearTimeout(deb); deb = setTimeout(load, 220); };
    await load();
}

/* ---------------------------------------------------------- flight detail */
async function viewFlight(root, fnStr) {
    const fn = Number(fnStr);
    const d = await api(`/api/flights/${fn}`);
    const f = d.flight, s = d.summary || {};
    const warn = d.events.filter((e) => e.severity === 'warning');

    root.innerHTML = `
      <div class="stack">
        <div class="row">
          <h2 style="margin:0;font-size:19px">Flight ${fn}</h2>
          <span class="badge">${esc((f.flight_status || '').replace(/_/g, ' '))}</span>
          <span class="muted small">${dtOf(f.local_start)} local &middot; ${dtOf(f.zulu_start)} Z
            &middot; ${esc(f.source_file)}</span>
          <span class="spacer"></span>
          ${d.prev ? `<a class="iconbtn" href="#/flight/${d.prev.flight_number}">← ${d.prev.flight_number}</a>` : ''}
          ${d.next ? `<a class="iconbtn" href="#/flight/${d.next.flight_number}">${d.next.flight_number} →</a>` : ''}
        </div>

        <div class="tiles">
          ${tile('Recording length', hms(f.duration_s), '', `${n0(f.n_samples)} samples`)}
          ${tile('Engine running', hms(s.engine_run_s), '', s.mean_gph ? `${n1(s.mean_gph)} gph` : '')}
          ${tile('Hobbs / Tach', n2(f.hobbs_start), '', `tach ${n2(f.tach_start)}`)}
          ${tile('Peak CHT', n0(s.max_cht_h), '°F', `spread to ${n0(s.max_cht_d)}°F`, (s.max_cht_h ?? 0) >= 460)}
          ${tile('Peak TIT', n0(s.max_turbo_inlet_t), '°F', '', (s.max_turbo_inlet_t ?? 0) >= 1650)}
          ${tile('Oil', n0(s.max_oil_temp), '°F', `min ${n0(s.min_oil_press)} psi`)}
          ${tile('Fuel used', n1(s.fuel_used_gal), 'gal', `${n1(s.fuel_start_gal)} → ${n1(s.fuel_end_gal)} gal`)}
          ${tile('Findings', n0(d.events.length), '', `${s.n_warning || 0} warning, ${s.n_caution || 0} caution`, (s.n_warning || 0) > 0)}
        </div>

        ${warn.length ? `<div class="banner"><strong>${warn.length} warning-level finding${warn.length === 1 ? '' : 's'}:</strong>
           ${esc(warn.slice(0, 3).map((e) => e.detail).join(' • '))}${warn.length > 3 ? ' …' : ''}</div>` : ''}

        <div class="card">
          <div class="row" style="margin-bottom:10px">
            <h2 style="margin:0">Channels over time</h2>
            <span class="spacer"></span>
            <span class="seg" id="mode">
              <button data-mode="chart" class="on">Stacked</button>
              <button data-mode="norm">Overlaid</button>
              <button data-mode="table">Table</button></span>
            <select id="normhow" hidden title="How the overlaid channels are rescaled">
              <option value="z">z-score</option>
              <option value="minmax">min–max 0–1</option></select>
            <button class="iconbtn" id="btn-reset">Reset selection</button>
          </div>
          <p class="note" id="mode-note"></p>
          <div id="picker" class="picker" style="margin-bottom:10px"></div>
          <p class="note" id="picker-note" hidden style="color:var(--critical)"></p>
          <div id="legend" class="legendrow"></div>
          <div id="plot" class="plot"></div>
          <div id="table" class="tablewrap" hidden></div>
        </div>

        <div class="filters">
          <div class="field"><label for="regime">Analysis window</label>
            <select id="regime">
              <option value="running">Engine running (RPM &gt; 500)</option>
              <option value="cruise">Above 1200 RPM</option>
              <option value="power">Above 2000 RPM</option>
              <option value="all">Whole recording</option></select></div>
          <div class="spacer small muted" id="regime-note"></div>
        </div>

        <div class="card"><h2>Channel statistics</h2>
          <p class="note" id="stats-note"></p>
          <div class="tablewrap" id="stats"></div></div>

        <div class="card">
          <div class="row" style="margin-bottom:10px">
            <h2 style="margin:0">One channel against another</h2>
            <span class="spacer"></span>
            <span class="seg" id="scatmode">
              <button data-m="points" class="on">Points</button>
              <button data-m="density">Density</button></span>
          </div>
          <div class="row" style="margin-bottom:10px">
            <div class="field"><label for="sx">Horizontal</label><select id="sx"></select></div>
            <div class="field"><label for="sy">Vertical</label><select id="sy"></select></div>
            <button class="iconbtn" id="swap" title="Swap the axes">⇄ Swap</button>
          </div>
          <p class="note" id="scat-note"></p>
          <div id="scat" class="plot" style="height:430px"></div>
          <div id="scat-stats" class="tiles" style="margin-top:14px"></div></div>

        <div class="card"><h2>Findings on this recording</h2>
          <p class="note">Click a row to move the chart to that moment.</p>
          <div class="tablewrap" style="max-height:420px;overflow-y:auto" id="ev"></div></div>
      </div>`;

    renderEventTable(el('ev'), d.events, { showFlight: false });

    const explorer = setupExplorer(fn, d, () => refreshStats());
    const scatter = setupScatter(fn);

    const refreshStats = () => {
        loadStats(fn, explorer.selected(), el('regime').value);
        scatter.reload(el('regime').value);
    };
    el('regime').onchange = refreshStats;
    refreshStats();
}

function renderEventTable(node, events, opts = {}) {
    if (!events.length) {
        node.innerHTML = '<div class="empty">No findings — every channel stayed inside its limits.</div>';
        return;
    }
    const sorted = [...events].sort((a, b) =>
        (SEV_RANK[a.severity] - SEV_RANK[b.severity]) || (a.t_start - b.t_start));
    node.innerHTML = `<table class="data"><thead><tr>
        ${opts.showFlight ? '<th class="num">Flight</th><th>Date</th>' : ''}
        <th>Severity</th><th>Type</th><th class="num">At</th><th class="num">For</th>
        <th>Detail</th></tr></thead><tbody>
      ${sorted.map((e) => `<tr class="eventrow ${e.severity}${opts.showFlight ? ' clickable' : ''}"
            data-t="${e.t_start}" ${opts.showFlight ? `data-flight="${e.flight_number}"` : ''}>
          ${opts.showFlight ? `<td class="num"><a href="#/flight/${e.flight_number}">${e.flight_number}</a></td>
            <td class="muted">${dateOf(e.local_start)}</td>` : ''}
          <td>${badge(e.severity)}</td>
          <td>${esc(e.kind.replace(/_/g, ' '))}</td>
          <td class="num mono">${clock(e.t_start)}</td>
          <td class="num">${e.duration_s > 1 ? hms(e.duration_s) : '—'}</td>
          <td class="wrap">${esc(e.detail)}</td></tr>`).join('')}</tbody></table>`;
}

const MODE_NOTE = {
    chart: 'Channels are stacked by unit and share one time axis, crosshair and tooltip. ' +
           'Red lines mark published limits.',
    norm:  'Every channel rescaled onto one axis so their shapes can be compared directly. ' +
           'The tooltip still reports the real reading in its own units.',
    table: 'Every channel read at the same instants, so the rows line up.',
};

/* The explorer: parameter picker + stacked per-unit panels. */
function setupExplorer(fn, detail, onChange) {
    const dead = new Set(META.dead_channels);
    const usable = META.params.filter((p) => p.kind !== 'text');
    let selected = new Set(META.default_series.filter((k) => !dead.has(k)));
    let mode = 'chart';
    let lastData = null;

    // Colour is bound to the channel up front, so a series keeps its hue
    // whatever else is on screen.  Per-cylinder channels take the slot for
    // their cylinder number, which makes hue mean "cylinder 3" consistently
    // across the CHT and EGT panels.
    let slot = 0;
    usable.forEach((p) => {
        if (p.key in COLOR_OF) return;
        const cyl = p.key.match(/^(?:cht|egt)([1-6])$/);
        COLOR_OF[p.key] = cyl ? PALETTE[Number(cyl[1]) - 1] : PALETTE[slot++ % PALETTE.length];
    });

    const groups = {};
    usable.forEach((p) => (groups[p.group] ||= []).push(p));

    el('picker').innerHTML = Object.entries(groups).map(([g, ps]) => `
        <div class="grp"><h4>${esc(META.groups[g] || g)}</h4>
          ${ps.map((p) => `<label class="${p.dead ? 'dead' : ''}"
             title="${p.dead ? 'This channel is empty for every recording' : esc(p.label)}">
             <input type="checkbox" value="${p.key}" ${selected.has(p.key) ? 'checked' : ''}
                    ${p.dead ? 'disabled' : ''}>
             <span class="swatch" style="background:${css(COLOR_OF[p.key])}"></span>
             <span>${esc(p.label)}${p.unit ? ` <span class="muted">${esc(p.unit)}</span>` : ''}</span>
           </label>`).join('')}
        </div>`).join('');

    el('picker').addEventListener('change', (e) => {
        const k = e.target.value;
        if (e.target.checked) {
            // Never cycle the palette: eight slots, so eight series per panel.
            const panel = panelOf(META.params.find((p) => p.key === k));
            const inPanel = [...selected].filter(
                (s2) => panelOf(META.params.find((p) => p.key === s2)) === panel).length;
            if (mode === 'chart' && inPanel >= MAX_PER_PANEL) {
                e.target.checked = false;
                note(`Up to ${MAX_PER_PANEL} channels per panel — clear one from ` +
                     `${panelTitle(panel)} first.`);
                return;
            }
            if (mode !== 'chart' && selected.size >= MAX_PER_PANEL) {
                e.target.checked = false;
                note(`Up to ${MAX_PER_PANEL} channels at once in this view.`);
                return;
            }
            selected.add(k);
        } else {
            selected.delete(k);
        }
        note('');
        draw().then(onChange);
    });

    function note(msg) {
        el('picker-note').textContent = msg;
        el('picker-note').hidden = !msg;
    }

    el('btn-reset').onclick = () => {
        selected = new Set(META.default_series.filter((k) => !dead.has(k)));
        el('picker').querySelectorAll('input').forEach((i) => (i.checked = selected.has(i.value)));
        note('');
        draw().then(onChange);
    };
    el('mode').querySelectorAll('button').forEach((b) => {
        b.onclick = () => {
            mode = b.dataset.mode;
            el('mode').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
            el('plot').hidden = mode === 'table';
            el('table').hidden = mode !== 'table';
            el('normhow').hidden = mode !== 'norm';
            el('mode-note').textContent = MODE_NOTE[mode];
            draw().then(() => {
                if (mode !== 'table' && el('plot').data) Plotly.Plots.resize(el('plot'));
            });
        };
    });
    el('normhow').onchange = () => { if (lastData) drawNormalized(lastData); };
    el('mode-note').textContent = MODE_NOTE.chart;

    el('ev').addEventListener('click', (e) => {
        const tr = e.target.closest('tr[data-t]');
        if (!tr || !lastData || mode === 'table') return;
        const t = Number(tr.dataset.t) * 1000;
        Plotly.relayout(el('plot'), { 'xaxis.range': [t - 120e3, t + 120e3] });
        el('plot').scrollIntoView({ behavior: 'smooth', block: 'center' });
    });

    async function draw() {
        if (!selected.size) {
            plotMessage(el('plot'), '<div class="empty">Pick one or more channels above.</div>');
            el('legend').innerHTML = '';
            return;
        }
        await panel(el('plot'), async () => {
            el('legend').innerHTML = '<span class="muted small">Loading…</span>';
            const qs = `params=${[...selected].join(',')}&max_points=3000` +
                       (mode === 'chart' ? '' : '&align=1');
            lastData = await api(`/api/flights/${fn}/series?${qs}`);
            lastData.events = detail.events;
            if (mode === 'table') drawTable(lastData);
            else if (mode === 'norm') drawNormalized(lastData);
            else drawChart(lastData);
        }, (msg) => {
            plotMessage(el('plot'), `<div class="empty">${msg}</div>`);
            el('legend').innerHTML = '';
        });
    }
    draw();
    return { selected: () => [...selected] };
}

/* One panel per unit; every panel shares the x-axis.  Never two scales on one
   frame - that is the dual-axis anti-pattern. */
function drawChart(data) {
    const keys = Object.keys(data.series);
    const panels = {};
    keys.forEach((k) => {
        const s = data.series[k];
        (panels[panelOf({ group: s.group, unit: s.unit })] ||= []).push(k);
    });
    const units = Object.keys(panels);
    const N = units.length;
    const GAP = 0.055;
    const h = (1 - GAP * (N - 1)) / N;

    const traces = [], layout = { ...plotTheme() };
    layout.hovermode = 'x unified';
    layout.height = Math.max(250, N * (N > 4 ? 135 : 175) + 52);
    layout.margin = { l: 62, r: 20, t: 8, b: 44 };
    layout.shapes = [];
    layout.annotations = [];

    units.forEach((u, i) => {
        const idx = N - i;                       // panel 1 at the bottom
        const ax = idx === 1 ? 'yaxis' : `yaxis${idx}`;
        const yref = idx === 1 ? 'y' : `y${idx}`;
        const top = 1 - i * (h + GAP);

        panels[u].forEach((k) => {
            const s = data.series[k];
            traces.push({
                type: 'scattergl', mode: 'lines', name: s.label,
                x: s.t.map((t) => t * 1000), y: s.y,
                yaxis: yref, line: { width: 2, color: css(COLOR_OF[k]), shape: 'linear' },
                connectgaps: false,
                hovertemplate: `<b>%{y:.1f}</b> ${s.unit || ''} · ${s.label}<extra></extra>`,
            });
            // Published limits only - a caution band on every channel is noise.
            const lim = s.limits;
            if (lim && lim.red != null && panels[u].length <= 4) {
                layout.shapes.push({
                    type: 'line', xref: 'paper', x0: 0, x1: 1, yref,
                    y0: lim.red, y1: lim.red,
                    line: { color: css('--critical'), width: 1 }, opacity: 0.55, layer: 'below',
                });
                layout.annotations.push({
                    xref: 'paper', x: 1, xanchor: 'right', yref, y: lim.red, yanchor: 'bottom',
                    text: `${s.label} limit ${lim.red}`, showarrow: false,
                    font: { size: 9, color: css('--critical') },
                });
            }
        });

        layout[ax] = {
            ...axisTheme(),
            domain: [Math.max(0, top - h), top],
            title: { text: u === '—' ? '' : panelTitle(u),
                     font: { size: 10, color: css('--ink-3') } },
            zeroline: false,
        };
    });

    // Warning-level findings as bands across every panel.
    (data.events || []).filter((e) => e.severity === 'warning' && e.t_end > e.t_start + 1)
        .slice(0, 60).forEach((e) => {
            layout.shapes.push({
                type: 'rect', xref: 'x', yref: 'paper',
                x0: e.t_start * 1000, x1: e.t_end * 1000, y0: 0, y1: 1,
                fillcolor: css('--critical'), opacity: 0.09, line: { width: 0 }, layer: 'below',
            });
        });

    layout.xaxis = timeAxis(data);
    layout.spikedistance = -1;
    layout.hoverdistance = 40;

    Plotly.react(el('plot'), traces, layout, PLOT_CFG);
    drawLegend(data, keys);
}

function timeAxis(data) {
    return {
        ...axisTheme(), type: 'date', tickformat: '%H:%M:%S',
        anchor: 'y', showspikes: true, spikemode: 'across', spikethickness: 1,
        spikecolor: css('--axis'), spikedash: 'solid',
        rangeslider: { visible: true, thickness: 0.05, bgcolor: css('--plane'),
                       bordercolor: css('--hairline'), borderwidth: 1 },
        title: { text: `Elapsed time from ${data.start ? data.start.slice(11, 19) : 'start'} local`,
                 font: { size: 10, color: css('--ink-3') } },
    };
}

// Every series is named in text beside its swatch: the palette's light-mode
// steps sit below 3:1 on the surface, so identity never rests on hue alone.
function drawLegend(data, keys, suffix) {
    el('legend').innerHTML = keys.map((k) => {
        const s = data.series[k];
        return `<span class="item"><span class="swatch" style="background:${css(COLOR_OF[k])}"></span>
                ${esc(s.label)}${s.unit ? ` <span class="muted">(${esc(s.unit)})</span>` : ''}</span>`;
    }).join('') + `<span class="item muted" style="margin-left:auto">
        ${suffix || `${n0(data.returned)} of ${n0(data.n_samples)} samples plotted`}</span>`;
}

/* Overlaid view: every channel rescaled onto one axis.
   This is the legitimate form of "put them on the same scale" - softmax is not,
   because it is exponential and normalises across the whole vector, so on a
   20 000-sample series every value collapses towards zero and the few largest
   samples absorb the mass.  z-score and min-max are monotonic and preserve the
   shape, which is the thing being compared. */
function rescale(y, how) {
    const v = y.filter((d) => d != null && isFinite(d));
    if (!v.length) return { out: y, note: '' };
    if (how === 'minmax') {
        const lo = v.reduce((a, b) => Math.min(a, b), Infinity);
        const hi = v.reduce((a, b) => Math.max(a, b), -Infinity);
        return hi > lo
            ? { out: y.map((d) => d == null ? null : (d - lo) / (hi - lo)),
                note: `${n1(lo)}–${n1(hi)}` }
            : { out: y.map((d) => d == null ? null : 0.5), note: `constant ${n1(lo)}` };
    }
    const m = v.reduce((a, b) => a + b, 0) / v.length;
    const sd = Math.sqrt(v.reduce((a, b) => a + (b - m) ** 2, 0) / Math.max(1, v.length - 1));
    return sd > 0
        ? { out: y.map((d) => d == null ? null : (d - m) / sd), note: `μ ${n1(m)}, σ ${n1(sd)}` }
        : { out: y.map((d) => d == null ? null : 0), note: `constant ${n1(m)}` };
}

function drawNormalized(data) {
    const how = el('normhow').value;
    const keys = Object.keys(data.series);
    const notes = {};
    const traces = keys.map((k) => {
        const s = data.series[k];
        const { out, note } = rescale(s.y, how);
        notes[k] = note;
        return {
            type: 'scattergl', mode: 'lines', name: s.label,
            x: s.t.map((t) => t * 1000), y: out, customdata: s.y,
            line: { width: 2, color: css(COLOR_OF[k]) }, connectgaps: false,
            hovertemplate: `<b>%{customdata:.1f}</b> ${s.unit || ''} · ${s.label}<extra></extra>`,
        };
    });
    Plotly.react(el('plot'), traces, {
        ...plotTheme(), hovermode: 'x unified', height: 440,
        margin: { l: 62, r: 20, t: 8, b: 44 },
        xaxis: timeAxis(data),
        yaxis: { ...axisTheme(), zeroline: how === 'z', zerolinecolor: css('--axis'),
                 title: { text: how === 'z' ? 'Standard deviations from the mean'
                                            : 'Scaled 0–1 within this recording',
                          font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);

    el('legend').innerHTML = keys.map((k) => {
        const s = data.series[k];
        return `<span class="item"><span class="swatch" style="background:${css(COLOR_OF[k])}"></span>
                ${esc(s.label)} <span class="muted">(${esc(notes[k])} ${esc(s.unit || '')})</span></span>`;
    }).join('') + `<span class="item muted" style="margin-left:auto">
        ${n0(data.returned)} of ${n0(data.n_samples)} samples plotted</span>`;
}

function drawTable(data) {
    const keys = Object.keys(data.series);
    const t = data.series[keys[0]].t;
    const step = Math.max(1, Math.ceil(t.length / 400));
    const rows = [];
    for (let i = 0; i < t.length; i += step) {
        rows.push(`<tr><td class="num mono">${clock(t[i])}</td>${
            keys.map((k) => `<td class="num">${
                data.series[k].y[i] == null ? '—' : data.series[k].y[i].toFixed(1)}</td>`).join('')
        }</tr>`);
    }
    el('table').innerHTML = `<p class="note">Every ${step === 1 ? 'plotted' : `${step}ᵗʰ plotted`}
        sample — ${rows.length} rows.</p>
      <table class="data"><thead><tr><th>Elapsed</th>
        ${keys.map((k) => `<th class="num">${esc(data.series[k].label)}${
            data.series[k].unit ? `<br><span class="muted">${esc(data.series[k].unit)}</span>` : ''}</th>`).join('')}
      </tr></thead><tbody>${rows.join('')}</tbody></table>`;
    el('legend').innerHTML = '';
}

/* ------------------------------------------------------------- statistics */
async function loadStats(fn, keys, regime) {
    if (!keys.length) {
        el('stats').innerHTML = '<div class="empty">Pick channels above to see their statistics.</div>';
        el('stats-note').textContent = '';
        return;
    }
    let d;
    try {
        d = await api(`/api/flights/${fn}/stats?params=${keys.join(',')}&regime=${regime}`);
    } catch (e) {
        console.error(e);
        el('stats').innerHTML = `<div class="empty">Could not load statistics: ${esc(e.message)}</div>`;
        return;
    }
    el('regime-note').textContent =
        `${hms(d.window_s)} of ${d.regime_label} · ${n0(d.n_window)} of ${n0(d.n_total)} samples`;
    el('stats-note').textContent =
        `Computed over every sample in the window, not the decimated series the chart draws.`;

    const num = (v, dp = 1) => v == null ? '—' : v.toFixed(dp);
    el('stats').innerHTML = `<table class="data"><thead><tr>
        <th>Channel</th><th class="num">n</th><th class="num">Min</th><th class="num">p5</th>
        <th class="num">Median</th><th class="num">Mean</th><th class="num">p95</th>
        <th class="num">Max</th><th class="num">SD</th><th>Outside limits</th>
      </tr></thead><tbody>
      ${d.channels.map((c) => {
        const faults = Object.entries(c.faults || {})
            .map(([code, n]) => `${code}×${n}`).join(' ');
        const outside = ['red', 'lo_red', 'amber', 'lo_amber']
            .filter((b) => c[`secs_${b}`] > 0)
            .map((b) => `<span class="badge ${b.includes('red') ? 'warning' : 'caution'}">
                 <span class="dot"></span>${hms(c[`secs_${b}`])} ${b.startsWith('lo') ? 'below' : 'above'}
                 ${c[`threshold_${b}`]}</span>`).join(' ');
        return `<tr>
          <td><span class="swatch" style="background:${css(COLOR_OF[c.key] || '--s1')};
              display:inline-block;margin-right:7px"></span>${esc(c.label)}
              <span class="muted">${esc(c.unit)}</span></td>
          <td class="num">${n0(c.n)}</td>
          <td class="num">${num(c.min, 2)}</td><td class="num">${num(c.p05, 2)}</td>
          <td class="num"><strong>${num(c.median, 2)}</strong></td>
          <td class="num">${num(c.mean, 2)}</td><td class="num">${num(c.p95, 2)}</td>
          <td class="num">${num(c.max, 2)}</td><td class="num">${num(c.std, 2)}</td>
          <td>${outside || (faults ? `<span class="muted small">${esc(faults)}</span>`
                                   : '<span class="muted">—</span>')}</td>
        </tr>`;
      }).join('')}</tbody></table>`;
}

/* -------------------------------------------------------------- scatter */
function setupScatter(fn) {
    const live = META.params.filter((p) => p.kind !== 'text' && !p.dead);
    const opts = live.map((p) =>
        `<option value="${p.key}">${esc(p.label)}${p.unit ? ` (${esc(p.unit)})` : ''}</option>`).join('');
    el('sx').innerHTML = opts;
    el('sy').innerHTML = opts;
    const has = (k) => live.some((p) => p.key === k);
    el('sx').value = has('mp') ? 'mp' : live[0].key;
    el('sy').value = has('fuel_pressure') ? 'fuel_pressure' : live[1].key;

    let mode = 'points';
    let regime = 'running';

    const load = () => {
        if (el('sx').value === el('sy').value) {
            plotMessage(el('scat'), '<div class="empty">Pick two different channels.</div>');
            el('scat-stats').innerHTML = '';
            el('scat-note').textContent = '';
            return Promise.resolve();
        }
        return panel(el('scat'), async () => {
            drawScatter(await api(
                `/api/flights/${fn}/scatter?x=${el('sx').value}&y=${el('sy').value}` +
                `&regime=${regime}`), mode);
        });
    };
    ['sx', 'sy'].forEach((id) => el(id).onchange = load);
    el('swap').onclick = () => {
        const a = el('sx').value; el('sx').value = el('sy').value; el('sy').value = a; load();
    };
    el('scatmode').querySelectorAll('button').forEach((b) => {
        b.onclick = () => {
            mode = b.dataset.m;
            el('scatmode').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
            load();
        };
    });
    return { reload: (r) => { regime = r; load(); } };
}

// Sequential ramp: one hue, light to dark, for a magnitude (density, or time).
const seqScale = (fromSurface) => {
    const stops = [['--seq-100', 0], ['--seq-250', .25], ['--seq-400', .5],
                   ['--seq-550', .75], ['--seq-700', 1]];
    const base = stops.map(([v, at]) => [at, css(v)]);
    return fromSurface ? [[0, css('--surface-1')], [0.001, css('--seq-100')], ...base.slice(1)] : base;
};

function drawScatter(d, mode) {
    if (!d.points) {
        plotMessage(el('scat'), `<div class="empty">${esc(d.message || 'No paired samples.')}</div>`);
        el('scat-stats').innerHTML = '';
        return;
    }
    const xlab = `${d.x.label}${d.x.unit ? ` (${d.x.unit})` : ''}`;
    const ylab = `${d.y.label}${d.y.unit ? ` (${d.y.unit})` : ''}`;
    const traces = [];

    if (mode === 'density') {
        traces.push({
            type: 'heatmap', x: d.density.x, y: d.density.y, z: d.density.z,
            colorscale: seqScale(true), zsmooth: false,
            colorbar: { title: { text: 'samples', font: { size: 10, color: css('--ink-3') } },
                        thickness: 10, outlinewidth: 0, tickfont: { size: 9, color: css('--ink-3') } },
            hovertemplate: `${xlab}: %{x}<br>${ylab}: %{y}<br><b>%{z}</b> samples<extra></extra>`,
        });
    } else {
        traces.push({
            type: 'scattergl', mode: 'markers', x: d.points.x, y: d.points.y,
            marker: {
                size: 4, opacity: 0.45, color: d.points.t, colorscale: seqScale(false),
                colorbar: { title: { text: 'elapsed', font: { size: 10, color: css('--ink-3') } },
                            thickness: 10, outlinewidth: 0,
                            tickfont: { size: 9, color: css('--ink-3') },
                            tickvals: [d.points.t[0], d.points.t[d.points.t.length - 1]],
                            ticktext: [clock(d.points.t[0]), clock(d.points.t[d.points.t.length - 1])] },
            },
            customdata: d.points.t,
            hovertemplate: `${xlab}: %{x}<br>${ylab}: %{y}<br>at %{customdata:.0f}s<extra></extra>`,
        });
    }

    if (d.slope != null) {
        const xs = [minOf(d.density.x), maxOf(d.density.x)];
        traces.push({
            type: 'scatter', mode: 'lines', x: xs,
            y: xs.map((v) => d.slope * v + d.intercept),
            line: { width: 2, color: css('--s2') }, hoverinfo: 'skip',
        });
    }

    Plotly.react(el('scat'), traces, {
        ...plotTheme(), height: 430, margin: { l: 66, r: 16, t: 8, b: 48 },
        xaxis: { ...axisTheme(), title: { text: xlab, font: { size: 10, color: css('--ink-3') } } },
        yaxis: { ...axisTheme(), title: { text: ylab, font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);

    el('scat-note').textContent =
        `${n0(d.n)} paired samples with the ${d.regime_label}` +
        (mode === 'points' ? `, ${n0(d.shown)} drawn, shaded by when in the recording they occurred.`
                           : ', binned by density.') +
        ' Each axis keeps its own units — a scatter needs no rescaling.';

    const strength = Math.abs(d.pearson ?? 0);
    el('scat-stats').innerHTML =
        tile('Pearson r', d.pearson == null ? '—' : d.pearson.toFixed(3), '',
             strength > .9 ? 'very strong linear relationship'
             : strength > .7 ? 'strong' : strength > .4 ? 'moderate' : 'weak or none') +
        tile('Spearman ρ', d.spearman == null ? '—' : d.spearman.toFixed(3), '',
             'rank correlation — catches a monotonic but non-linear fit') +
        tile('Least-squares fit', d.slope == null ? '—' : d.slope.toFixed(3), '',
             d.slope == null ? '' :
             `${d.y.unit || 'y'} per ${d.x.unit || 'x'}, intercept ${d.intercept.toFixed(2)}`) +
        tile('Paired samples', n0(d.n), '', `of the ${d.regime_label} window`);
}

/* ----------------------------------------------------------------- trends */
const TREND_METRICS = [
    ['max_cht_h', 'Peak CHT (hottest cylinder)', '°F'],
    ['max_turbo_inlet_t', 'Peak TIT', '°F'],
    ['max_cht_d', 'Peak CHT spread', '°F'],
    ['max_egt_d', 'Peak EGT spread', '°F'],
    ['max_oil_temp', 'Peak oil temperature', '°F'],
    ['min_oil_press', 'Minimum oil pressure', 'psi'],
    ['min_volts', 'Minimum bus volts', 'V'],
    ['mean_gph', 'Average fuel flow', 'gph'],
    ['max_rpm', 'Peak RPM', 'rpm'],
    ['max_mp', 'Peak manifold pressure', 'inHg'],
    ['engine_run_s', 'Engine running time', 's'],
];

async function viewTrends(root) {
    root.innerHTML = `
      <div class="filters">
        <div class="field"><label for="t-metric">Metric</label>
          <select id="t-metric">${TREND_METRICS.map(([k, l]) =>
            `<option value="${k}">${l}</option>`).join('')}</select></div>
        <div class="field"><label for="t-status">Recording type</label>
          <select id="t-status"><option value="flight">Flights only</option>
            <option value="all">All recordings</option>
            <option value="engine_on_only">Engine on only</option>
            <option value="power_on_only">Power on only</option></select></div>
        <div class="field"><label for="t-cyl">Per-cylinder</label>
          <select id="t-cyl"><option value="cht">CHT</option><option value="egt">EGT</option></select></div>
      </div>
      <div class="stack">
        <div class="card"><h2 id="t-title"></h2>
          <p class="note">One point per recording, in date order. The line is a 10-recording
             rolling mean — a drift in that line is what matters, not any single flight.</p>
          <div id="p-trend" class="plot" style="height:360px"></div></div>
        <div class="card"><h2 id="c-title"></h2>
          <p class="note">Peak temperature reached by each cylinder, every flight. A cylinder
             pulling away from the group over months is the signal worth chasing.</p>
          <div id="p-cyl" class="plot" style="height:400px"></div>
          <div id="c-legend" class="legendrow"></div></div>
      </div>`;

    const load = async () => {
        const metric = el('t-metric').value, status = el('t-status').value;
        const [, label, unit] = TREND_METRICS.find(([k]) => k === metric);
        el('t-title').textContent = `${label} by recording`;
        const d = await api(`/api/trend?metric=${metric}&status=${status}`);
        drawTrend(d, label, unit);
    };
    const loadCyl = async () => {
        const prefix = el('t-cyl').value, status = el('t-status').value;
        el('c-title').textContent = `Peak ${prefix.toUpperCase()} per cylinder`;
        drawCylinders(await api(`/api/trend/cylinders?prefix=${prefix}&status=${status}`));
    };
    el('t-metric').onchange = load;
    el('t-cyl').onchange = loadCyl;
    el('t-status').onchange = () => { load(); loadCyl(); };
    await Promise.all([load(), loadCyl()]);
}

function rolling(arr, w) {
    const out = [];
    let sum = 0, n = 0;
    const buf = [];
    for (const v of arr) {
        buf.push(v);
        if (v != null) { sum += v; n++; }
        if (buf.length > w) { const g = buf.shift(); if (g != null) { sum -= g; n--; } }
        out.push(n ? sum / n : null);
    }
    return out;
}

function drawTrend(d, label, unit) {
    const pts = d.points.filter((p) => p.value != null);
    const x = pts.map((p) => p.local_start);
    const y = pts.map((p) => d.metric === 'engine_run_s' ? p.value / 3600 : p.value);
    const u = d.metric === 'engine_run_s' ? 'h' : unit;
    Plotly.react(el('p-trend'), [
        {
            type: 'scattergl', mode: 'markers', name: label, x, y,
            marker: { size: 6, color: css('--s1'), opacity: 0.55,
                      line: { width: 2, color: css('--surface-1') } },
            customdata: pts.map((p) => p.flight_number),
            hovertemplate: `Flight %{customdata}<br>%{x|%Y-%m-%d}<br><b>%{y:.1f}</b> ${u}<extra></extra>`,
        },
        {
            type: 'scattergl', mode: 'lines', name: '10-recording mean', x, y: rolling(y, 10),
            line: { width: 2, color: css('--s2') }, hoverinfo: 'skip',
        },
    ], {
        ...plotTheme(),
        margin: { l: 60, r: 18, t: 8, b: 40 },
        xaxis: { ...axisTheme(), type: 'date' },
        yaxis: { ...axisTheme(), title: { text: `${label} (${u})`, font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);

    el('p-trend').removeAllListeners('plotly_click');
    el('p-trend').on('plotly_click', (e) => {
        const fn = e.points[0].customdata;
        if (fn) location.hash = `#/flight/${fn}`;
    });
}

function drawCylinders(d) {
    const x = d.points.map((p) => p.local_start);
    const traces = [1, 2, 3, 4, 5, 6].map((i) => ({
        type: 'scattergl', mode: 'lines', name: `Cylinder ${i}`,
        x, y: rolling(d.points.map((p) => p[`c${i}`]), 5),
        line: { width: 2, color: css(PALETTE[i - 1]) },
        hovertemplate: `Cylinder ${i}<br>%{x|%Y-%m-%d}<br><b>%{y:.0f}</b> °F<extra></extra>`,
    }));
    Plotly.react(el('p-cyl'), traces, {
        ...plotTheme(), hovermode: 'x unified',
        margin: { l: 60, r: 18, t: 8, b: 40 },
        xaxis: { ...axisTheme(), type: 'date' },
        yaxis: { ...axisTheme(),
                 title: { text: `Peak ${d.prefix.toUpperCase()} (°F)`, font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);
    el('c-legend').innerHTML = [1, 2, 3, 4, 5, 6].map((i) =>
        `<span class="item"><span class="swatch" style="background:${css(PALETTE[i - 1])}"></span>
         Cylinder ${i}</span>`).join('') +
        `<span class="item muted" style="margin-left:auto">5-flight rolling mean</span>`;
}


/* ------------------------------------------------------------------ fleet */
const FLEET_DEFAULT = ['cht_h', 'turbo_inlet_t', 'oil_press', 'oil_temp',
                       'fuel_pressure', 'volts'];

async function viewFleet(root) {
    const live = META.params.filter((p) => p.kind !== 'text' && !p.dead);
    const chanOpts = live.map((p) =>
        `<option value="${p.key}">${esc(p.label)}${p.unit ? ` (${esc(p.unit)})` : ''}</option>`).join('');
    const metrics = await api('/api/fleet/metrics');
    const metricOpts = metrics.map((m) =>
        `<option value="${m.key}">${esc(m.label)}${m.unit ? ` (${esc(m.unit)})` : ''}</option>`).join('');

    root.innerHTML = `
      <div class="filters">
        <div class="field"><label for="fl-status">Recordings</label>
          <select id="fl-status">
            <option value="flight">Flights only</option>
            <option value="all">All recordings</option>
            <option value="engine_on_only">Engine on only</option>
            <option value="power_on_only">Power on only</option></select></div>
        <div class="field"><label for="fl-regime">Engine regime</label>
          <select id="fl-regime">
            <option value="power">Above 2000 RPM</option>
            <option value="cruise">Above 1200 RPM</option>
            <option value="running">Engine running</option>
            <option value="all">Every sample</option></select></div>
        <div class="field"><label for="fl-from">From</label>
          <input id="fl-from" type="date" min="${dateOf(META.first_flight)}"
                 max="${dateOf(META.last_flight)}"></div>
        <div class="field"><label for="fl-to">To</label>
          <input id="fl-to" type="date" min="${dateOf(META.first_flight)}"
                 max="${dateOf(META.last_flight)}"></div>
        <button class="iconbtn" id="fl-clear">Clear dates</button>
        <div class="spacer small muted" id="fl-scope"></div>
      </div>

      <div class="stack">
        <div class="card"><h2>Channel statistics across recordings</h2>
          <p class="note" id="fl-stats-note"></p>
          <div id="fl-picker" class="picker" style="margin-bottom:12px"></div>
          <div class="tablewrap" id="fl-stats"></div></div>

        <div class="card">
          <div class="row" style="margin-bottom:10px">
            <h2 style="margin:0">Where each recording sat</h2>
            <span class="spacer"></span>
            <div class="field"><label for="fl-dist">Channel</label>
              <select id="fl-dist">${chanOpts}</select></div>
          </div>
          <p class="note">The middle half of each recording (dark band), the 5th to 95th
             percentile (light band), and the median. A peak-per-flight line says a cylinder
             touched a number once; this says where it lived. Click a point to open the flight.</p>
          <div id="fl-distplot" class="plot" style="height:420px"></div>
          <div id="fl-distlegend" class="legendrow"></div></div>

        <div class="card">
          <div class="row" style="margin-bottom:10px">
            <h2 style="margin:0">One channel against another, every sample</h2>
            <span class="spacer"></span>
            <span class="seg" id="fl-scatmode">
              <button data-m="density" class="on">Density</button>
              <button data-m="points">Points</button></span>
          </div>
          <div class="row" style="margin-bottom:10px">
            <div class="field"><label for="fl-sx">Horizontal</label>
              <select id="fl-sx">${chanOpts}</select></div>
            <div class="field"><label for="fl-sy">Vertical</label>
              <select id="fl-sy">${chanOpts}</select></div>
            <button class="iconbtn" id="fl-swap">⇄ Swap</button>
          </div>
          <p class="note" id="fl-scatnote">Pooling every sample across the fleet scans
             1.8 million rows, so the first draw of a new pair takes a few seconds.</p>
          <div id="fl-scat" class="plot" style="height:440px"></div>
          <div id="fl-scatstats" class="tiles" style="margin-top:14px"></div></div>

        <div class="card">
          <div class="row" style="margin-bottom:10px">
            <h2 style="margin:0">One point per recording</h2>
            <span class="spacer"></span>
            <div class="field"><label for="fl-mx">Horizontal</label>
              <select id="fl-mx">${metricOpts}</select></div>
            <div class="field"><label for="fl-my">Vertical</label>
              <select id="fl-my">${metricOpts}</select></div>
          </div>
          <p class="note">Each recording reduced to two numbers, so all of them fit on one
             chart. Click a point to open that flight.</p>
          <div id="fl-mscat" class="plot" style="height:420px"></div>
          <div id="fl-mstats" class="tiles" style="margin-top:14px"></div></div>
      </div>`;

    const has = (k) => live.some((p) => p.key === k);
    el('fl-dist').value = has('cht_h') ? 'cht_h' : live[0].key;
    el('fl-sx').value = has('mp') ? 'mp' : live[0].key;
    el('fl-sy').value = has('fuel_pressure') ? 'fuel_pressure' : live[1].key;
    el('fl-mx').value = metrics.some((m) => m.key === 'hobbs_start') ? 'hobbs_start' : metrics[0].key;
    el('fl-my').value = metrics.some((m) => m.key === 'max_cht_h') ? 'max_cht_h' : metrics[1].key;

    let selected = new Set(FLEET_DEFAULT.filter(has));
    const groups = {};
    live.forEach((p) => (groups[p.group] ||= []).push(p));
    el('fl-picker').innerHTML = Object.entries(groups).map(([g, ps]) => `
        <div class="grp"><h4>${esc(META.groups[g] || g)}</h4>
          ${ps.map((p) => `<label><input type="checkbox" value="${p.key}"
             ${selected.has(p.key) ? 'checked' : ''}>
             <span>${esc(p.label)}${p.unit ? ` <span class="muted">${esc(p.unit)}</span>` : ''}</span>
           </label>`).join('')}
        </div>`).join('');

    const scope = () => {
        const p = new URLSearchParams({ status: el('fl-status').value, regime: el('fl-regime').value });
        if (el('fl-from').value) p.set('date_from', el('fl-from').value);
        if (el('fl-to').value) p.set('date_to', el('fl-to').value);
        return p.toString();
    };

    let scatMode = 'density';

    function loadStats() {
        if (!selected.size) {
            el('fl-stats').innerHTML = '<div class="empty">Pick one or more channels.</div>';
            return Promise.resolve();
        }
        return panel(el('fl-stats'), async () => {
            renderFleetStats(await api(
                `/api/fleet/stats?params=${[...selected].join(',')}&${scope()}`));
        }, (msg) => { el('fl-stats').innerHTML = `<div class="empty">${msg}</div>`; });
    }

    function loadDist() {
        el('fl-distlegend').innerHTML = '<span class="muted small">Loading…</span>';
        return panel(el('fl-distplot'), async () => {
            drawDistribution(await api(
                `/api/fleet/distribution?param=${el('fl-dist').value}&${scope()}`));
        }, (msg) => {
            plotMessage(el('fl-distplot'), `<div class="empty">${msg}</div>`);
            el('fl-distlegend').innerHTML = '';
        });
    }

    function loadScatter() {
        if (el('fl-sx').value === el('fl-sy').value) {
            plotMessage(el('fl-scat'), '<div class="empty">Pick two different channels.</div>');
            el('fl-scatstats').innerHTML = '';
            return Promise.resolve();
        }
        el('fl-scatnote').textContent =
            'Scanning every sample across the fleet — the first draw of a new pair takes '
            + 'a few seconds.';
        return panel(el('fl-scat'), async () => {
            drawFleetScatter(await api(
                `/api/fleet/scatter?x=${el('fl-sx').value}&y=${el('fl-sy').value}&${scope()}`),
                scatMode);
        }, (msg) => {
            plotMessage(el('fl-scat'), `<div class="empty">${msg}</div>`);
            el('fl-scatnote').textContent = '';
            el('fl-scatstats').innerHTML = '';
        });
    }

    function loadMetricScatter() {
        const p = new URLSearchParams({ x: el('fl-mx').value, y: el('fl-my').value,
                                        status: el('fl-status').value });
        if (el('fl-from').value) p.set('date_from', el('fl-from').value);
        if (el('fl-to').value) p.set('date_to', el('fl-to').value);
        return panel(el('fl-mscat'), async () => {
            drawMetricScatter(await api(`/api/fleet/flights?${p}`));
        }, (msg) => {
            plotMessage(el('fl-mscat'), `<div class="empty">${msg}</div>`);
            el('fl-mstats').innerHTML = '';
        });
    }

    el('fl-picker').addEventListener('change', (e) => {
        e.target.checked ? selected.add(e.target.value) : selected.delete(e.target.value);
        loadStats();
    });
    el('fl-dist').onchange = loadDist;
    ['fl-sx', 'fl-sy'].forEach((id) => el(id).onchange = loadScatter);
    el('fl-swap').onclick = () => {
        const a = el('fl-sx').value; el('fl-sx').value = el('fl-sy').value;
        el('fl-sy').value = a; loadScatter();
    };
    el('fl-scatmode').querySelectorAll('button').forEach((b) => {
        b.onclick = () => {
            scatMode = b.dataset.m;
            el('fl-scatmode').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
            loadScatter();
        };
    });
    ['fl-mx', 'fl-my'].forEach((id) => el(id).onchange = loadMetricScatter);
    el('fl-clear').onclick = () => {
        el('fl-from').value = ''; el('fl-to').value = ''; reloadAll();
    };
    ['fl-status', 'fl-regime', 'fl-from', 'fl-to'].forEach((id) => el(id).onchange = reloadAll);

    function reloadAll() { loadStats(); loadDist(); loadScatter(); loadMetricScatter(); }
    reloadAll();
}

function renderFleetStats(d) {
    el('fl-scope').textContent = d.n_flights
        ? `${n0(d.n_flights)} recordings · ${n1(d.window_s / 3600)} h ${d.regime_label}` +
          ` · ${dateOf(d.first)} to ${dateOf(d.last)}`
        : 'no recordings match these filters';
    el('fl-stats-note').textContent =
        'Count, mean, standard deviation, minimum and maximum are exact over every sample. ' +
        'Percentiles are across recordings, not pooled over samples — pooling weights a ' +
        'three-hour flight sixty times a three-minute run-up.';

    if (!d.channels.length) {
        el('fl-stats').innerHTML = '<div class="empty">No recordings match these filters.</div>';
        return;
    }
    const num = (v, dp = 1) => v == null ? '—' : v.toFixed(dp);
    el('fl-stats').innerHTML = `<table class="data grouped">
      <thead>
        <tr><th></th><th class="num" colspan="5" style="border-bottom:0">Pooled over every sample</th>
            <th class="num" colspan="3" style="border-bottom:0">Median of each recording</th>
            <th></th></tr>
        <tr><th>Channel</th>
            <th class="num">Samples</th><th class="num">Min</th><th class="num">Mean</th>
            <th class="num">SD</th><th class="num">Max</th>
            <th class="num">p5</th><th class="num">Median</th><th class="num">p95</th>
            <th>Time outside limits</th></tr>
      </thead><tbody>
      ${d.channels.map((c) => {
        const fm = c.flight_median || {};
        const outside = ['red', 'lo_red', 'amber', 'lo_amber']
            .filter((b) => c[`secs_${b}`] > 0)
            .map((b) => `<span class="badge ${b.includes('red') ? 'warning' : 'caution'}">
                 <span class="dot"></span>${hms(c[`secs_${b}`])} ${b.startsWith('lo') ? 'below' : 'above'}
                 limit, ${c[`flights_${b}`]} recording${c[`flights_${b}`] === 1 ? '' : 's'}</span>`).join(' ');
        return `<tr>
          <td>${esc(c.label)} <span class="muted">${esc(c.unit)}</span>
              ${c.limits && c.limit_verified === false
                ? '<span class="muted small" title="Threshold derived from this aircraft, not published">*</span>' : ''}</td>
          <td class="num">${n0(c.n)}</td><td class="num">${num(c.min, 1)}</td>
          <td class="num"><strong>${num(c.mean, 1)}</strong></td>
          <td class="num">${num(c.std, 1)}</td><td class="num">${num(c.max, 1)}</td>
          <td class="num">${num(fm.p05, 1)}</td>
          <td class="num"><strong>${num(fm.median, 1)}</strong></td>
          <td class="num">${num(fm.p95, 1)}</td>
          <td>${outside || '<span class="muted">—</span>'}</td></tr>`;
      }).join('')}</tbody></table>
      <p class="note" style="margin-top:10px">* threshold derived from this aircraft's own
         history, not a published limit — see <a href="#/quality">Data quality</a>.</p>`;
}

function drawDistribution(d) {
    if (!d.points.length) {
        plotMessage(el('fl-distplot'), '<div class="empty">No recordings match these filters.</div>');
        el('fl-distlegend').innerHTML = '';
        return;
    }
    const x = d.points.map((p) => p.local_start);
    const at = (k) => d.points.map((p) => p[k]);
    const band = (lo, hi, a) => ([
        { type: 'scatter', mode: 'lines', x, y: at(lo), line: { width: 0 },
          hoverinfo: 'skip', showlegend: false },
        { type: 'scatter', mode: 'lines', x, y: at(hi), line: { width: 0 },
          fill: 'tonexty', fillcolor: alpha('--s1', a), hoverinfo: 'skip', showlegend: false },
    ]);
    const traces = [
        ...band('p05', 'p95', 0.13),
        ...band('q1', 'q3', 0.28),
        {
            type: 'scatter', mode: 'lines+markers', x, y: at('median'),
            line: { width: 2, color: css('--s1') },
            marker: { size: 5, color: css('--s1'), line: { width: 2, color: css('--surface-1') } },
            customdata: d.points.map((p) => [p.flight_number, p.p05, p.p95, p.max, p.n]),
            hovertemplate:
                `Flight %{customdata[0]} · %{x|%Y-%m-%d}<br>` +
                `median <b>%{y:.0f}</b> ${d.unit}<br>` +
                `p5 %{customdata[1]:.0f} – p95 %{customdata[2]:.0f}, peak %{customdata[3]:.0f}` +
                `<br>%{customdata[4]:,} samples<extra></extra>`,
        },
    ];
    const layout = {
        ...plotTheme(), height: 420, margin: { l: 64, r: 20, t: 8, b: 42 },
        xaxis: { ...axisTheme(), type: 'date' },
        yaxis: { ...axisTheme(),
                 title: { text: `${d.label} (${d.unit})`, font: { size: 10, color: css('--ink-3') } } },
        shapes: [], annotations: [],
    };
    if (d.limits && d.limits.red != null) {
        layout.shapes.push({ type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y',
                             y0: d.limits.red, y1: d.limits.red,
                             line: { color: css('--critical'), width: 1 }, opacity: 0.55 });
        layout.annotations.push({ xref: 'paper', x: 1, xanchor: 'right', y: d.limits.red,
                                  yanchor: 'bottom', text: `limit ${d.limits.red}`, showarrow: false,
                                  font: { size: 9, color: css('--critical') } });
    }
    Plotly.react(el('fl-distplot'), traces, layout, PLOT_CFG);
    el('fl-distplot').removeAllListeners('plotly_click');
    el('fl-distplot').on('plotly_click', (e) => {
        const cd = e.points[0].customdata;
        if (cd) location.hash = `#/flight/${cd[0]}`;
    });
    el('fl-distlegend').innerHTML = `
      <span class="item"><span class="swatch" style="background:${css('--s1')}"></span>Median</span>
      <span class="item"><span class="swatch" style="height:10px;background:${alpha('--s1', .28)}"></span>25th–75th percentile</span>
      <span class="item"><span class="swatch" style="height:10px;background:${alpha('--s1', .13)}"></span>5th–95th percentile</span>
      <span class="item muted" style="margin-left:auto">${n0(d.points.length)} recordings · ${d.regime_label}</span>`;
}

function drawFleetScatter(d, mode) {
    if (!d.points) {
        plotMessage(el('fl-scat'), `<div class="empty">${esc(d.message || 'No paired samples.')}</div>`);
        el('fl-scatstats').innerHTML = '';
        return;
    }
    const xlab = `${d.x.label}${d.x.unit ? ` (${d.x.unit})` : ''}`;
    const ylab = `${d.y.label}${d.y.unit ? ` (${d.y.unit})` : ''}`;
    const traces = [];
    if (mode === 'density') {
        traces.push({
            type: 'heatmap', x: d.density.x, y: d.density.y, z: d.density.z,
            colorscale: seqScale(true),
            colorbar: { title: { text: 'samples', font: { size: 10, color: css('--ink-3') } },
                        thickness: 10, outlinewidth: 0, tickfont: { size: 9, color: css('--ink-3') } },
            hovertemplate: `${xlab}: %{x}<br>${ylab}: %{y}<br><b>%{z}</b> samples<extra></extra>`,
        });
    } else {
        traces.push({
            type: 'scattergl', mode: 'markers', x: d.points.x, y: d.points.y,
            marker: {
                size: 3, opacity: 0.35, color: d.points.day, colorscale: seqScale(false),
                colorbar: { title: { text: 'date', font: { size: 10, color: css('--ink-3') } },
                            thickness: 10, outlinewidth: 0,
                            tickfont: { size: 9, color: css('--ink-3') },
                            tickvals: [minOf(d.points.day), maxOf(d.points.day)],
                            ticktext: [d.points.first_date, d.points.last_date] },
            },
            customdata: d.points.flight,
            hovertemplate: `${xlab}: %{x}<br>${ylab}: %{y}<br>flight %{customdata}<extra></extra>`,
        });
    }
    if (d.slope != null) {
        const xs = [minOf(d.density.x), maxOf(d.density.x)];
        traces.push({ type: 'scatter', mode: 'lines', x: xs,
                      y: xs.map((v) => d.slope * v + d.intercept),
                      line: { width: 2, color: css('--s2') }, hoverinfo: 'skip' });
    }
    Plotly.react(el('fl-scat'), traces, {
        ...plotTheme(), height: 440, margin: { l: 66, r: 16, t: 8, b: 48 },
        xaxis: { ...axisTheme(), title: { text: xlab, font: { size: 10, color: css('--ink-3') } } },
        yaxis: { ...axisTheme(), title: { text: ylab, font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);

    el('fl-scatnote').textContent =
        `${n0(d.n)} paired samples from ${n0(d.n_flights)} recordings, ${d.regime_label}. ` +
        (mode === 'points'
            ? `${n0(d.shown)} drawn, shaded by date so a drift over the period shows up. `
            : 'Binned by density — a scatter of a million points is a solid block. ') +
        'Each axis keeps its own units.';
    el('fl-scatstats').innerHTML = corrTiles(d);
}

function corrTiles(d, noun = 'Paired samples') {
    const strength = Math.abs(d.pearson ?? 0);
    return tile('Pearson r', d.pearson == null ? '—' : d.pearson.toFixed(3), '',
                strength > .9 ? 'very strong linear relationship'
                : strength > .7 ? 'strong' : strength > .4 ? 'moderate' : 'weak or none') +
        tile('Spearman ρ', d.spearman == null ? '—' : d.spearman.toFixed(3), '',
             'rank correlation — catches a monotonic but non-linear fit') +
        tile('Least-squares fit', d.slope == null ? '—' : d.slope.toFixed(3), '',
             d.slope == null ? '' :
             `${d.y.unit || 'y'} per ${d.x.unit || 'x'}, intercept ${d.intercept.toFixed(2)}`) +
        tile(noun, n0(d.n), '', d.n_flights ? `from ${n0(d.n_flights)} recordings` : '');
}

function drawMetricScatter(d) {
    if (!d.points.length) {
        plotMessage(el('fl-mscat'), '<div class="empty">No recordings match these filters.</div>');
        el('fl-mstats').innerHTML = '';
        return;
    }
    const xlab = `${d.x.label}${d.x.unit ? ` (${d.x.unit})` : ''}`;
    const ylab = `${d.y.label}${d.y.unit ? ` (${d.y.unit})` : ''}`;
    const xs = d.points.map((p) => p.x), ys = d.points.map((p) => p.y);
    const traces = [{
        type: 'scattergl', mode: 'markers', x: xs, y: ys,
        marker: { size: 7, color: css('--s1'), opacity: 0.6,
                  line: { width: 2, color: css('--surface-1') } },
        customdata: d.points.map((p) => [p.flight_number, p.local_start.slice(0, 10)]),
        hovertemplate: `Flight %{customdata[0]} · %{customdata[1]}<br>` +
                       `${xlab}: <b>%{x:.1f}</b><br>${ylab}: <b>%{y:.1f}</b><extra></extra>`,
    }];
    if (d.slope != null) {
        const lim = [minOf(xs), maxOf(xs)];
        traces.push({ type: 'scatter', mode: 'lines', x: lim,
                      y: lim.map((v) => d.slope * v + d.intercept),
                      line: { width: 2, color: css('--s2') }, hoverinfo: 'skip' });
    }
    Plotly.react(el('fl-mscat'), traces, {
        ...plotTheme(), height: 420, margin: { l: 66, r: 16, t: 8, b: 48 },
        xaxis: { ...axisTheme(), title: { text: xlab, font: { size: 10, color: css('--ink-3') } } },
        yaxis: { ...axisTheme(), title: { text: ylab, font: { size: 10, color: css('--ink-3') } } },
    }, PLOT_CFG);
    el('fl-mscat').removeAllListeners('plotly_click');
    el('fl-mscat').on('plotly_click', (e) => {
        const cd = e.points[0].customdata;
        if (cd) location.hash = `#/flight/${cd[0]}`;
    });
    el('fl-mstats').innerHTML = corrTiles({ ...d, n_flights: 0 }, 'Recordings');
}

/* ----------------------------------------------------------------- events */
async function viewEvents(root) {
    const q = new URLSearchParams((location.hash.split('?')[1] || ''));
    const kinds = [...new Set(META._kinds || [])];
    root.innerHTML = `
      <div class="filters">
        <div class="field"><label for="e-cat">Category</label>
          <select id="e-cat"><option value="all">All</option>
            <option value="exceedance">Limit exceedance</option>
            <option value="sensor">Sensor / probe</option>
            <option value="recording">Recording</option></select></div>
        <div class="field"><label for="e-sev">Severity</label>
          <select id="e-sev"><option value="all">All</option>
            <option value="warning">Warning</option><option value="caution">Caution</option>
            <option value="info">Info</option></select></div>
        <div class="field"><label for="e-kind">Type</label>
          <select id="e-kind"><option value="all">All</option>
            ${kinds.map((k) => `<option value="${k}">${k.replace(/_/g, ' ')}</option>`).join('')}</select></div>
        <div class="field"><label for="e-param">Channel</label>
          <select id="e-param"><option value="all">All</option>
            ${META.params.map((p) => `<option value="${p.key}">${esc(p.label)}</option>`).join('')}</select></div>
        <div class="spacer small muted" id="e-count"></div>
      </div>
      <div class="card"><div class="tablewrap" id="e-table"></div></div>`;

    if (q.get('kind')) el('e-kind').value = q.get('kind');
    if (q.get('severity')) el('e-sev').value = q.get('severity');

    const load = async () => {
        const p = new URLSearchParams({
            category: el('e-cat').value, severity: el('e-sev').value,
            kind: el('e-kind').value, param: el('e-param').value, limit: 600,
        });
        el('e-table').innerHTML = '<div class="loading">Loading…</div>';
        const rows = await api(`/api/events?${p}`);
        renderEventTable(el('e-table'), rows, { showFlight: true });
        el('e-count').textContent = `${rows.length}${rows.length === 600 ? '+ (showing first 600)' : ''} findings`;
    };
    ['e-cat', 'e-sev', 'e-kind', 'e-param'].forEach((id) => el(id).onchange = load);
    await load();
}

/* ---------------------------------------------------------------- quality */
async function viewQuality(root) {
    const d = await api('/api/quality');
    const byParam = {};
    d.fault_totals.forEach((r) => {
        byParam[r.param] ||= { param: r.param, total: 0, codes: {} };
        byParam[r.param].total += r.samples;
        byParam[r.param].codes[r.code] = r.samples;
    });
    const label = (k) => (META.params.find((p) => p.key === k) || {}).label || k;
    const codes = [...new Set(d.fault_totals.map((r) => r.code))];

    root.innerHTML = `
      <div class="stack">
        <div class="banner">
          These are limitations of the recording and of the ingest, not of the engine.
          Read this page before trusting any number elsewhere in the app.
        </div>

        <div class="grid cols-2">
          <div class="card"><h2>Channels with no data</h2>
            <p class="note">Present in every export and empty in all ${n0(META.n_flights)} of them.
               The CGR-30P has no GPS feed wired on this installation, so nothing downstream of
               it — including any map or groundspeed view — is possible from this data.</p>
            <div class="tablewrap"><table class="data"><thead><tr>
              <th>Channel</th><th>Group</th></tr></thead><tbody>
              ${d.dead_channels.map((c) => `<tr><td>${esc(c.label)}</td>
                <td class="muted">${esc(META.groups[c.group] || c.group)}</td></tr>`).join('')
                || '<tr><td colspan="2" class="muted">None — every channel carries data.</td></tr>'}
            </tbody></table></div></div>

          <div class="card"><h2>Record keeping</h2>
            <p class="note">Gaps and steps found by comparing recordings against each other.</p>
            <div class="tablewrap" style="max-height:300px;overflow-y:auto">
              <table class="data"><thead><tr><th>Finding</th><th>Ref</th><th>Detail</th></tr></thead>
              <tbody>${d.fleet_events.map((e) => `<tr class="eventrow ${e.severity}">
                  <td>${badge(e.severity, e.kind.replace(/_/g, ' '))}</td>
                  <td class="mono">${esc(e.ref)}</td>
                  <td class="wrap">${esc(e.detail)}</td></tr>`).join('')
                  || '<tr><td colspan="3" class="muted">Nothing found.</td></tr>'}
              </tbody></table></div></div>
        </div>

        <div class="card"><h2>Probe faults by channel</h2>
          <p class="note">Samples the recorder could not read. ${
            Object.entries(META.fault_codes).map(([c, t]) =>
              `<strong>${c}</strong> — ${esc(t)}`).join('; ')}.
            <strong>CORRUPT</strong> — a reading outside anything physically possible,
            dropped by the ingest.</p>
          <div class="tablewrap"><table class="data"><thead><tr>
            <th>Channel</th>${codes.map((c) => `<th class="num">${c}</th>`).join('')}
            <th class="num">Total samples</th></tr></thead><tbody>
            ${Object.values(byParam).sort((a, b) => b.total - a.total).map((r) => `<tr>
              <td><a href="#/events?kind=probe_a2d">${esc(label(r.param))}</a></td>
              ${codes.map((c) => `<td class="num">${r.codes[c] ? n0(r.codes[c]) : '—'}</td>`).join('')}
              <td class="num"><strong>${n0(r.total)}</strong></td></tr>`).join('')}
          </tbody></table></div></div>

        <div class="card"><h2>Thresholds that are not published limits</h2>
          <p class="note">These bounds drive caution and warning findings but are not
             airworthiness figures. Edit them in <span class="mono">app/params.py</span>.</p>
          <div class="tablewrap"><table class="data"><thead><tr>
            <th>Channel</th><th>Basis</th></tr></thead><tbody>
            ${d.unverified_limits.map((u) => `<tr><td>${esc(u.label)}</td>
              <td class="wrap muted">${esc(u.note || '')}</td></tr>`).join('')}
          </tbody></table></div></div>

        <div class="card"><h2>Ingest</h2>
          <div class="grid cols-2">
            <div><h3 style="font-size:12px;margin:0 0 6px">Header position</h3>
              <p class="note">Which line the channel header landed on. Two variants exist, so a
                 fixed skip count would silently mis-read one of them.</p>
              <table class="data"><thead><tr><th class="num">Line</th><th class="num">Files</th></tr></thead>
                <tbody>${d.header_variants.map((h) => `<tr>
                  <td class="num">${h.header_line + 1}</td><td class="num">${h.n}</td></tr>`).join('')}
                </tbody></table></div>
            <div><h3 style="font-size:12px;margin:0 0 6px">Files needing attention</h3>
              ${d.ingest_issues.length
                ? `<table class="data"><thead><tr><th>File</th><th>Issue</th></tr></thead><tbody>
                    ${d.ingest_issues.map((i) => `<tr><td class="mono">${esc(i.source_file)}</td>
                      <td class="wrap">${esc(i.detail)}</td></tr>`).join('')}</tbody></table>`
                : `<p class="note">All ${n0(META.n_flights)} exports parsed cleanly.</p>`}
            </div>
          </div>
        </div>
      </div>`;
}

/* -------------------------------------------------------------- bootstrap */
function applyTheme(t) {
    if (t === 'system') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', t);
    try { localStorage.setItem('n38701-theme', t); } catch { /* private window */ }
    el('theme').textContent = { system: 'Auto', light: 'Light', dark: 'Dark' }[t];
}

async function boot() {
    let saved = 'system';
    try { saved = localStorage.getItem('n38701-theme') || 'system'; } catch { /* ignore */ }
    applyTheme(saved);
    el('theme').onclick = () => {
        const order = ['system', 'light', 'dark'];
        const cur = el('theme').textContent === 'Auto' ? 'system'
            : el('theme').textContent === 'Light' ? 'light' : 'dark';
        applyTheme(order[(order.indexOf(cur) + 1) % 3]);
        route();
    };

    const [meta, ov] = await Promise.all([api('/api/meta'), api('/api/overview')]);
    META = meta;
    META._kinds = [...new Set(ov.events_by_kind.map((e) => e.kind))].sort();

    el('sub').textContent =
        `${META.aircraft.type} · ${META.aircraft.engine} · ${META.aircraft.recorder}`;
    el('tail').textContent = META.aircraft.tail || 'N38701';

    window.addEventListener('hashchange', route);
    route();
}

boot().catch((e) => {
    el('view').innerHTML = `<div class="card"><h2>Could not start</h2>
      <p class="note">${esc(e.message)}</p>
      <p class="note">Build the database first:<br>
      <span class="mono">uv run python -m app.etl --csv-dir scratch --db n38701_analysis.db</span><br>
      <span class="mono">uv run python -m app.analysis --db n38701_analysis.db</span></p></div>`;
});
