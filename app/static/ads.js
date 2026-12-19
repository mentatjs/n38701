/* Airworthiness Directive tracker pages.
   Loaded before app.js; uses its helpers (api, el, esc, badge, tile) only from
   inside functions, which run after both files are in. */

const AD_STATUS = {
    overdue:        { sev: 'warning', label: 'Overdue' },
    unread:         { sev: 'warning', label: 'Not read yet' },
    due_soon:       { sev: 'caution', label: 'Due soon' },
    no_record:      { sev: 'caution', label: 'No record' },
    verify:         { sev: 'info',    label: 'Check if it applies' },
    ok:             { sev: null,      label: 'OK' },
    event:          { sev: null,      label: 'On event' },
    complied:       { sev: null,      label: 'Complied' },
    terminated:     { sev: null,      label: 'Closed' },
    not_applicable: { sev: 'none',    label: 'Not applicable' },
};
const AD_SECTIONS = { engine: 'Engine', propeller: 'Propeller', airframe: 'Airframe' };
const AD_APPLIES = { applies: 'Applies', check: 'Needs checking', not_applicable: 'Does not apply' };
let AD_FILTER = 'open';

function adBadge(status) {
    const s = AD_STATUS[status];
    if (s.sev === 'none') return `<span class="badge">${s.label}</span>`;
    if (!s.sev) return `<span class="badge ok"><span class="dot"></span>${s.label}</span>`;
    return badge(s.sev, s.label);
}

const adHours = (v) => v == null ? '—'
    : v.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });

/* Hours are stored as tach.  An entry logged by airframe total time, or from
   before this tach was fitted, reads as the total the logbook shows. */
let AD_TOTAL_OFFSET = null;
function adSetOffset(components) {
    const a = components.find((c) => c.kind === 'airframe');
    AD_TOTAL_OFFSET = a && a.ref_hours != null && a.ref_tach != null ? a.ref_hours - a.ref_tach : null;
}
function adAt(tach, source) {
    if (AD_TOTAL_OFFSET != null && (tach < 0 || source === 'total time')) {
        return `${adHours(tach + AD_TOTAL_OFFSET)} h airframe total`;
    }
    return `tach ${adHours(tach)}`;
}

function adRecurring(t) {
    if (t.type === 'event') return 'On event';
    if (t.type === 'spar') return 'At 5,000 factored h';
    if (t.type !== 'recurring') return 'One-time';
    const every = [];
    if (t.hours) every.push(`${t.hours.toLocaleString()} h`);
    if (t.months) every.push(t.months % 12 || t.months === 12 ? `${t.months} months` : `${t.months / 12} years`);
    return `Every ${every.join(' or ')}`;
}

function adNextDue(t) {
    const parts = [];
    if (t.due_date) {
        parts.push(`${t.due_date} <span class="muted">(${t.days_left < 0
            ? `${-t.days_left} days ago` : `${t.days_left} days`})</span>`);
    }
    if (t.due_tach != null) {
        parts.push(`${adAt(t.due_tach, t.last?.tach_source)} <span class="muted">(${t.hours_left < 0
            ? `${adHours(-t.hours_left)} h over` : `${adHours(t.hours_left)} h left`})</span>`);
    }
    if (parts.length) return parts.join('<br>');
    if (t.status === 'not_applicable' || t.status === 'complied' || t.status === 'terminated') return '—';
    return `<span class="muted">${esc(t.message || t.deadline || '')}</span>`;
}

async function adSend(method, path, body) {
    const r = await fetch(`/api/ads${path}`, {
        method, headers: { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail
            : (data.detail || []).map((d) => `${d.loc.at(-1)}: ${d.msg}`).join('; ') || `Error ${r.status}`);
    }
    return data;
}

/* Runs a form's save, keeping the typed values on screen if it fails. */
function adForm(id, save) {
    const form = document.getElementById(id);
    form.onsubmit = async (ev) => {
        ev.preventDefault();
        const msg = form.querySelector('.formmsg');
        const button = form.querySelector('button[type=submit]');
        button.disabled = true;
        msg.textContent = '';
        try {
            await save(Object.fromEntries(new FormData(form)));
            route();
        } catch (e) {
            msg.textContent = e.message;
            button.disabled = false;
        }
    };
}
const adNum = (v) => v === '' || v == null ? null : Number(v);

/* ---------------------------------------------------------------- tracker */
function adRows(items) {
    return items.flatMap((i) => i.tasks.map((t, n) => `
      <tr class="clickable" data-ad="${esc(i.ad_number)}">
        <td><a class="mono" href="#/ads/${encodeURIComponent(i.ad_number)}">${esc(i.ad_number)}</a>
            ${i.also.length && !n ? `<div class="muted small">also ${i.also.map(esc).join(', ')}</div>` : ''}</td>
        <td>${dateOf(i.effective_date)}</td>
        <td class="wrap adsum"><strong>${esc(i.read ? t.title : i.subject || i.heading)}</strong>
            ${n ? '' : `<div class="muted small">${esc(i.summary || i.heading)}</div>
            ${i.has_document ? `<a class="small adoc" target="_blank" rel="noopener"
                href="/api/ads/document/${encodeURIComponent(i.ad_number)}">Read AD (${i.document_type.toUpperCase()})</a>` : ''}`}</td>
        <td>${adBadge(t.status)}${i.read && !i.confirmed && t.status !== 'not_applicable' && !n
            ? '<div class="muted small">summary not confirmed</div>' : ''}</td>
        <td>${t.last ? `${esc(t.last.date)}<div class="muted small">${t.last.tach == null
            ? 'no tach' : adAt(t.last.tach, t.last.tach_source)}</div>` : '—'}</td>
        <td class="wrap adnarrow">${esc(t.last?.method || '—')}</td>
        <td>${adRecurring(t)}</td>
        <td class="adnarrow wrap">${adNextDue(t)}</td>
        <td>${esc(t.last?.logbook_ref || '—')}</td>
      </tr>`)).join('');
}

const adShown = (items) => items.filter((i) => AD_FILTER === 'all'
    || (AD_FILTER === 'open' ? i.status !== 'not_applicable'
        : i.tasks.some((t) => ['overdue', 'due_soon', 'unread', 'no_record', 'verify'].includes(t.status))));

async function viewAds(root) {
    const d = await api('/api/ads');
    adSetOffset(d.components);
    const comp = Object.fromEntries(d.components.map((c) => [c.kind, c]));
    const c = d.counts;

    const section = (kind) => {
        const all = d.items.filter((i) => i.section === kind);
        const show = adShown(all);
        const p = comp[kind];
        return `<div class="card"><h2>${AD_SECTIONS[kind]}</h2>
          <p class="note">${esc([p.make, p.model].filter(Boolean).join(' '))} · S/N ${esc(p.serial || '—')} ·
             ${p.hours == null ? 'hours unknown' : `${adHours(p.hours)} h ${esc(p.hours_label)}`} ·
             ${show.length} of ${all.length} ADs shown</p>
          ${show.length ? `<div class="tablewrap"><table class="data adgrid"><thead><tr>
            <th>AD #</th><th>Effective</th><th>Requirement</th><th>Status</th><th>Last complied</th>
            <th>Method of compliance</th><th>Recurring</th><th>Next due</th><th>Logbook page</th>
          </tr></thead><tbody>${adRows(show)}</tbody></table></div>`
        : `<div class="empty">${all.length ? 'Nothing to show with this filter.'
            : 'No ADs yet. Use “Check FAA for updates”.'}</div>`}</div>`;
    };

    root.innerHTML = `
      <div class="stack">
        <div class="tiles">
          ${tile('Tach', d.tach ? adHours(d.tach.tach) : '—', 'h', d.tach
            ? `${d.tach.estimated ? 'estimated after last recording' : d.tach.source}, ${d.tach.date}` : 'no reading')}
          ${tile('Overdue', c.overdue, '', '', c.overdue > 0)}
          ${tile('Due soon', c.due_soon, '', `within ${esc(d.settings.alert_hours)} h or ${esc(d.settings.alert_days)} days`)}
          ${tile('No record', c.no_record, '', 'applies, nothing logged')}
          ${tile('To check', c.verify, '', 'depends on installed parts')}
          ${tile('Not read yet', c.unread, '', 'ask Claude to read these', c.unread > 0)}
        </div>
        <div class="row">
          <span class="seg" id="ad-filter">${[['open', 'Hide not applicable'], ['action', 'Needs action'], ['all', 'All']]
            .map(([k, l]) => `<button data-f="${k}" class="${AD_FILTER === k ? 'on' : ''}">${l}</button>`).join('')}</span>
          <button class="iconbtn spacer" id="ad-sync">Check FAA for updates</button>
          <a class="iconbtn" href="#/ads-print">Printable list</a>
          <a class="iconbtn" href="#/ads-setup">Aircraft and settings</a>
        </div>
        <div class="muted small" id="ad-syncmsg">${d.settings.last_sync
            ? `Last complete FAA check ${dtOf(d.settings.last_sync)}` : 'Never checked against the FAA'}</div>
        <div class="banner">This is a tracking aid, not an airworthiness record. The summaries were read by Claude
          from the FAA text; your mechanic and logbooks decide what applies and what was done. Searches go by model,
          so ADs on other installed equipment can be missed. Add those under Aircraft and settings.</div>
        ${['engine', 'propeller', 'airframe'].map(section).join('')}
      </div>`;

    root.querySelectorAll('#ad-filter button').forEach((b) => {
        b.onclick = () => { AD_FILTER = b.dataset.f; route(); };
    });
    root.querySelectorAll('tr[data-ad]').forEach((tr) => {
        tr.onclick = (ev) => {
            if (!ev.target.closest('a')) location.hash = `#/ads/${encodeURIComponent(tr.dataset.ad)}`;
        };
    });
    document.getElementById('ad-sync').onclick = async (ev) => {
        const button = ev.target, msg = document.getElementById('ad-syncmsg');
        button.disabled = true;
        msg.textContent = 'Checking the FAA site. The first run downloads every document and can take a minute or two…';
        try {
            const r = await adSend('POST', '/sync');
            const lines = [`${r.found} ADs found, ${r.new.length} new, ${r.changed.length} changed, ${r.dropped.length} no longer listed.`,
                ...r.warnings];
            if (location.hash.startsWith('#/ads')) await route();
            const after = document.getElementById('ad-syncmsg');
            if (after) after.innerHTML = lines.map(esc).join('<br>');
        } catch (e) {
            msg.textContent = `Could not check: ${e.message}`;
            button.disabled = false;
        }
    };
}

/* ------------------------------------------------------------------ one AD */
async function viewAd(root, encoded) {
    const number = decodeURIComponent(encoded);
    const d = await api('/api/ads');
    const i = d.items.find((x) => x.ad_number === number);
    if (!i) throw new Error(`AD ${number} is not being tracked.`);
    adSetOffset(d.components);
    const doc = `/api/ads/document/${encodeURIComponent(number)}`;

    root.innerHTML = `
      <div class="stack">
        <div><a href="#/ads">← All ADs</a></div>
        <div class="card"><h2>AD ${esc(number)} ${adBadge(i.status)}</h2>
          <p class="note">${esc(i.heading)} · effective ${dateOf(i.effective_date)}</p>
          <p>${esc(i.summary || 'Nobody has read this AD yet. Ask Claude to read the pending ADs, or open the document.')}</p>
          ${i.quote ? `<p class="small muted">From the AD: “${esc(i.quote)}”</p>` : ''}
          <div class="row">
            ${i.has_document ? `<a class="iconbtn" target="_blank" rel="noopener" href="${doc}">Read the stored AD (${i.document_type.toUpperCase()})</a>` : ''}
            <a class="iconbtn" target="_blank" rel="noopener" href="${esc(i.faa_url)}">Open at FAA</a>
          </div></div>

        <div class="grid cols-2">
          <div class="card"><h2>Does it apply?</h2>
            <p class="note">${esc(i.reason || 'Not read yet.')}</p>
            <form id="ad-applies" class="adform">
              <label>Applicability<select name="applicability">
                <option value="">As read${i.reason && i.applicability_source === 'reading' ? ` (${AD_APPLIES[i.applicability]})` : ''}</option>
                ${Object.entries(AD_APPLIES).map(([k, l]) => `<option value="${k}" ${
                    i.applicability_source === 'owner' && i.applicability === k ? 'selected' : ''}>${l}</option>`).join('')}
              </select></label>
              <label>Why<input type="text" name="note" value="${esc(i.note || '')}" placeholder="Part not installed, per logbook…"></label>
              ${i.read ? `<label>Summary checked against the AD by<input type="text" name="confirmed_by"
                 value="${esc(i.confirmed_by || '')}" placeholder="Name of owner or mechanic"></label>` : ''}
              ${i.confirmed ? `<div class="small muted">Confirmed ${esc(i.confirmed_on)}</div>` : ''}
              <div class="row"><button class="iconbtn" type="submit">Save</button><span class="formmsg"></span></div>
            </form></div>

          <div class="card"><h2>Log compliance</h2>
            <p class="note">Leave tach blank to fill it from the engine monitor (from Feb 2023). For older
              entries give the airframe total time instead.</p>
            <form id="ad-log" class="adform">
              <label>Requirement<select name="task">${i.tasks.map((t) =>
                  `<option value="${esc(t.key)}">${esc(t.title)}</option>`).join('')}</select></label>
              <div class="adpair">
                <label>Date<input type="date" name="date" required max="${d.today}"></label>
                <label>Logbook page<input type="text" name="logbook_ref"></label></div>
              <div class="adpair">
                <label>Tach<input type="number" step="0.01" min="0" name="tach"></label>
                <label>or airframe total<input type="number" step="0.1" min="0" name="airframe_total"></label></div>
              <label>Method of compliance<input type="text" name="method" placeholder="Inspected per SB 1245A"></label>
              <label>Done by<input type="text" name="performed_by"></label>
              ${i.tasks.some((t) => t.part_life) ? `<label>Hours already on the part when installed
                 <input type="number" step="0.1" min="0" name="part_hours" placeholder="0 if new"></label>` : ''}
              <label class="adcheck"><input type="checkbox" name="terminates"> This ends the requirement for good</label>
              <div class="row"><button class="iconbtn" type="submit">Save entry</button><span class="formmsg"></span></div>
            </form></div>
        </div>

        ${i.tasks.map((t) => `<div class="card"><h2>${esc(t.title)} ${adBadge(t.status)}</h2>
          <p class="note">${adRecurring(t)}${t.deadline ? ` · originally ${esc(t.deadline)}` : ''}${
              t.ends_when ? ` · ends when ${esc(t.ends_when)}` : ''}${t.message ? ` · ${esc(t.message)}` : ''}${
              t.note ? `<br>${esc(t.note)}` : ''}</p>
          ${t.due_date || t.due_tach != null ? `<p>Next due: ${adNextDue(t)}</p>` : ''}
          ${t.records.length ? `<div class="tablewrap"><table class="data"><thead><tr><th>Date</th><th>Hours</th>
            <th>Method</th><th>Logbook page</th><th>Done by</th><th></th></tr></thead><tbody>
            ${t.records.map((r) => `<tr><td>${esc(r.date)}</td>
              <td>${r.tach == null ? '—' : adAt(r.tach, r.tach_source)}${r.tach_source && r.tach_source !== 'entered' ? `<div class="muted small">from ${esc(r.tach_source)}</div>` : ''}</td>
              <td class="wrap">${esc(r.method || '—')}${r.terminates ? ' <strong>(terminating)</strong>' : ''}</td>
              <td>${esc(r.logbook_ref || '—')}</td><td>${esc(r.performed_by || '—')}</td>
              <td><button class="iconbtn" data-del="${r.id}">Delete</button></td></tr>`).join('')}
            </tbody></table></div>` : '<div class="muted small">Nothing logged yet.</div>'}</div>`).join('')}
      </div>`;

    adForm('ad-applies', (f) => adSend('PUT', `/applicability/${encodeURIComponent(number)}`, {
        applicability: f.applicability || null, note: f.note, confirmed_by: f.confirmed_by || '' }));
    adForm('ad-log', (f) => adSend('POST', '/compliance', {
        ad_number: number, task: f.task, date: f.date, tach: adNum(f.tach),
        airframe_total: adNum(f.airframe_total), part_hours: adNum(f.part_hours), method: f.method,
        logbook_ref: f.logbook_ref, performed_by: f.performed_by, terminates: !!f.terminates }));
    root.querySelectorAll('[data-del]').forEach((b) => {
        b.onclick = async () => {
            if (!confirm('Delete this compliance entry?')) return;
            try { await adSend('DELETE', `/compliance/${b.dataset.del}`); route(); }
            catch (e) { alert(e.message); }
        };
    });
}

/* ------------------------------------------------------------------- print */
function adPrintRow(i, t) {
    const na = t.status === 'not_applicable';
    const why = i.superseded ? t.message : (i.note || (i.applicability_source === 'reading' ? i.reason : ''));
    const open = { unread: 'Not read yet', verify: 'No record; applicability not checked' }[t.status] || 'No record';
    const method = t.last ? esc(t.last.method || '—') + (t.last.terminates ? ' (terminating action)' : '')
        : na ? '' : open;
    const next = na ? 'None' : t.status === 'complied' ? 'None (one-time)' : t.status === 'terminated' ? 'None (closed)'
        : t.due_date || t.due_tach != null ? `${adNextDue(t)}${t.status === 'overdue' ? '<br><strong>OVERDUE</strong>' : ''}`
        : t.type === 'one_time' ? esc(t.deadline || 'See AD') : esc(t.message || '');
    const recurs = !na && t.type !== 'one_time' ? `<div class="small">${adRecurring(t)}</div>` : '';
    return `<tr><td class="adno">${esc(i.ad_number)}</td>
        <td><strong>${esc(i.subject || i.heading)}</strong>${i.read ? `<div class="small">${esc(t.title)}</div>` : ''}</td>
        <td>${t.last ? `${esc(t.last.date)}<br>${t.last.tach == null ? 'hours not recorded'
            : adAt(t.last.tach, t.last.tach_source)}` : '—'}</td>
        <td>${na ? `<strong>Not applicable.</strong> ${esc(why || '')} ` : ''}${method}</td>
        <td>${next.replace(/\d{4}-\d{2}-\d{2}/g, '<span class="nobr">$&</span>')}${recurs}</td>
        <td>${esc(t.last?.logbook_ref || '—')}</td></tr>`;
}

async function viewAdPrint(root) {
    const d = await api('/api/ads');
    adSetOffset(d.components);
    const year = (i) => i.effective_date || '';
    root.innerHTML = `
      <div class="adprint">
        <div class="row noprint"><a href="#/ads">← All ADs</a>
          <button class="iconbtn spacer" id="ad-print">Print or save as PDF</button></div>
        <h1>${esc(META.aircraft.tail || 'N38701')} Airworthiness Directive Compliance</h1>
        <p>Printed ${d.today} · ${d.tach ? `tach ${adHours(d.tach.tach)}${d.tach.estimated ? ' (estimated)' : ''}
           as of ${d.tach.date}` : 'tach unknown'} · ${d.settings.last_sync
            ? `FAA list checked ${dateOf(d.settings.last_sync)}` : 'FAA list never checked'}</p>
        ${Object.entries(AD_SECTIONS).map(([kind, label]) => {
            const c = d.components.find((x) => x.kind === kind);
            const items = d.items.filter((i) => i.section === kind)
                .sort((a, b) => year(b).localeCompare(year(a)));
            return `<h2>${label}: ${esc([c.make, c.model].filter(Boolean).join(' '))}, S/N ${esc(c.serial || '—')}${
                c.hours == null ? '' : `, ${adHours(c.hours)} h ${esc(c.hours_label)}`}</h2>
              <table><colgroup><col style="width:9%"><col style="width:23%"><col style="width:14%">
                <col style="width:27%"><col style="width:17%"><col style="width:10%"></colgroup>
              <thead><tr><th>AD #</th><th>Subject</th><th>Date / hours of compliance</th>
                <th>Method of compliance</th><th>Date / hours next due</th><th>Logbook page</th></tr></thead>
              <tbody>${items.flatMap((i) => i.tasks.map((t) => adPrintRow(i, t))).join('')
                || '<tr><td colspan="6">No ADs on file.</td></tr>'}</tbody></table>`;
        }).join('')}
        <p class="small">Tracking aid only. The aircraft maintenance records are the official record of AD compliance.
          ADs on equipment not searched for may be missing.</p>
      </div>`;
    document.getElementById('ad-print').onclick = () => window.print();
}

/* ------------------------------------------------------------------- setup */
async function viewAdSetup(root) {
    const d = await api('/api/ads');
    const s = d.settings;
    root.innerHTML = `
      <div class="stack">
        <div><a href="#/ads">← All ADs</a></div>
        <div class="card"><h2>Hours and alerts</h2>
          <p class="note">A tach reading entered here is used until the engine monitor has a newer recording.</p>
          <form id="ad-settings" class="adform">
            <div class="adpair"><label>Current tach<input type="number" step="0.01" min="0" name="tach" value="${esc(s.tach || '')}"></label>
              <label>Read on<input type="date" name="tach_date" max="${d.today}" value="${esc(s.tach_date || '')}"></label></div>
            <div class="adpair"><label>Alert within hours<input type="number" min="0" name="alert_hours" required value="${esc(s.alert_hours)}"></label>
              <label>Alert within days<input type="number" min="0" step="1" name="alert_days" required value="${esc(s.alert_days)}"></label></div>
            <label>100-hour inspections since new, for hire or training (wing spar AD 2020-26-16)
              <input type="number" min="0" step="1" name="spar" value="${esc(s.spar_100h_inspections || '')}"></label>
            <div class="row"><button class="iconbtn" type="submit">Save</button><span class="formmsg"></span></div>
          </form></div>
        <div class="grid cols-3">${d.components.map((c) => `
          <div class="card"><h2>${AD_SECTIONS[c.kind]}</h2>
            <p class="note">The model must match the FAA's spelling exactly. Summaries were judged against the
               serial numbers on file when they were read, so ask for a re-read if you change one.</p>
            <form id="ad-comp-${c.kind}" class="adform">
              <label>Make<input type="text" name="make" value="${esc(c.make || '')}"></label>
              <label>Model<input type="text" name="model" required value="${esc(c.model || '')}"></label>
              <label>Serial number<input type="text" name="serial" value="${esc(c.serial || '')}"></label>
              <div class="adpair"><label>Hours<input type="number" step="0.1" min="0" name="ref_hours" value="${c.ref_hours ?? ''}"></label>
                <label>At tach<input type="number" step="0.01" min="0" name="ref_tach" value="${c.ref_tach ?? ''}"></label></div>
              <div class="adpair"><label>On<input type="date" name="ref_date" value="${esc(c.ref_date || '')}"></label>
                <label>Hours are<input type="text" name="hours_label" value="${esc(c.hours_label || '')}"></label></div>
              <div class="row"><button class="iconbtn" type="submit">Save</button><span class="formmsg"></span></div>
            </form></div>`).join('')}</div>
        <div class="card"><h2>Other equipment</h2>
          <p class="note">Extra FAA searches, for example a magneto or avionics model, or a single AD by number.
             They run at the next FAA check.</p>
          ${d.searches.map((x) => `<div class="row">${AD_SECTIONS[x.component]}: <span class="mono">${esc(x.model || x.ad_number)}</span>
             <button class="iconbtn" data-search="${x.id}">Remove</button></div>`).join('')}
          <form id="ad-search" class="adform">
            <div class="adpair"><label>Section<select name="component">${Object.entries(AD_SECTIONS).map(([k, l]) =>
                `<option value="${k}">${l}</option>`).join('')}</select></label>
              <label>Model<input type="text" name="model"></label>
              <label>or AD number<input type="text" name="ad_number"></label></div>
            <div class="row"><button class="iconbtn" type="submit">Add</button><span class="formmsg"></span></div>
          </form></div>
      </div>`;

    adForm('ad-settings', (f) => adSend('PUT', '/settings', {
        tach: adNum(f.tach), tach_date: f.tach_date || null, alert_hours: adNum(f.alert_hours),
        alert_days: adNum(f.alert_days), spar_100h_inspections: adNum(f.spar) }));
    d.components.forEach((c) => adForm(`ad-comp-${c.kind}`, (f) => adSend('PUT', `/components/${c.kind}`, {
        ...f, ref_hours: adNum(f.ref_hours), ref_tach: adNum(f.ref_tach), ref_date: f.ref_date || null })));
    adForm('ad-search', (f) => adSend('POST', '/searches', f));
    root.querySelectorAll('[data-search]').forEach((b) => {
        b.onclick = async () => {
            try { await adSend('DELETE', `/searches/${b.dataset.search}`); route(); }
            catch (e) { alert(e.message); }
        };
    });
}

/* Dashboard banner.  Optional: a tracker problem must not take down the
   engine dashboard, but it must say that alerts are unavailable. */
async function adBanner() {
    try {
        const a = await api('/api/ads/alerts');
        if (!a.total) return `<div class="banner">AD tracker is empty. <a href="#/ads">Check the FAA for ADs</a>.</div>`;
        const open = a.counts.no_record + a.counts.verify;
        if (!a.urgent.length && !open) return '';
        return `<div class="banner">${a.urgent.slice(0, 5).map((u) => `<div>${adBadge(u.status)}
              <a href="#/ads/${encodeURIComponent(u.ad_number)}">AD ${esc(u.ad_number)}</a>
              ${esc(u.status === 'unread' ? u.subject : u.title)} ${u.due_date || u.due_tach != null ? `— ${adNextDue(u).replace('<br>', ', ')}` : ''}</div>`).join('')}
            ${a.urgent.length > 5 ? `<div>and ${a.urgent.length - 5} more</div>` : ''}
            ${open ? `<div>${open} AD requirements have no compliance record or need checking.
              <a href="#/ads">Open the AD tracker</a>.</div>` : ''}</div>`;
    } catch (e) {
        console.error(e);
        return `<div class="banner"><strong>AD alerts unavailable:</strong> ${esc(e.message)}</div>`;
    }
}
