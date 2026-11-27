// Small progressive-enhancement helpers. Pages work without JS; this adds convenience.
(function () {
  // mobile menu
  const mb = document.querySelector('.menu-btn');
  if (mb) mb.addEventListener('click', () => document.querySelector('.sidebar').classList.toggle('open'));

  // colours: Light / Dark / Auto (follows the device), kept in a cookie so pages arrive in them. Charts take their
  // colours when drawn, so a page with charts reloads.
  const root = document.documentElement;
  const darkQ = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = (pref) => {
    const before = root.dataset.theme;
    root.dataset.themePref = pref;
    root.dataset.theme = pref === 'auto' ? (darkQ.matches ? 'dark' : 'light') : pref;
    document.querySelectorAll('[data-theme-set]').forEach((b) => b.classList.toggle('on', b.dataset.themeSet === pref));
    if (root.dataset.theme !== before && document.querySelector('canvas, .px-chart')) window.location.reload();
  };
  document.querySelectorAll('[data-theme-set]').forEach((b) => b.addEventListener('click', () => {
    document.cookie = `sb_theme=${b.dataset.themeSet}; path=/; max-age=31536000; samesite=lax`;
    applyTheme(b.dataset.themeSet);
  }));
  darkQ.addEventListener('change', () => { if (root.dataset.themePref === 'auto') applyTheme('auto'); });

  // confirm before destructive submits
  document.addEventListener('submit', (e) => {
    const msg = e.target.getAttribute('data-confirm');
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  // dialogs: <button data-open="dialogId">
  document.querySelectorAll('[data-open]').forEach((b) => b.addEventListener('click', () => {
    const d = document.getElementById(b.dataset.open);
    if (d) d.showModal();
  }));
  document.querySelectorAll('dialog [data-close]').forEach((b) => b.addEventListener('click', () => b.closest('dialog').close()));

  // duplicate phone check on contact forms
  const phone = document.querySelector('input[data-dupcheck]');
  if (phone) {
    const box = document.getElementById('dup-box');
    let t;
    phone.addEventListener('input', () => {
      clearTimeout(t);
      t = setTimeout(async () => {
        const v = phone.value.trim();
        if (v.replace(/\D/g, '').length < 8) { box.hidden = true; return; }
        const r = await fetch(`/contacts/check-phone?phone=${encodeURIComponent(v)}&exclude=${phone.dataset.dupcheck || 0}`);
        const j = await r.json();
        if (j.match) {
          box.innerHTML = `This number already belongs to <a href="/contacts/${j.match.id}">${escapeHtml(j.match.name)}</a>${j.match.organisation ? ' (' + escapeHtml(j.match.organisation) + ')' : ''}. Add a meeting to that card instead of creating a duplicate.`;
          box.hidden = false;
        } else box.hidden = true;
      }, 350);
    });
  }

  // location quick toggles (sample / contacted / visited)
  document.querySelectorAll('input[data-toggle-loc]').forEach((cb) => cb.addEventListener('change', async () => {
    const fd = new FormData();
    fd.append('field', cb.dataset.field);
    const r = await fetch(`/locations/${cb.dataset.toggleLoc}/toggle`, { method: 'POST', body: fd });
    if (!r.ok) { cb.checked = !cb.checked; alert('Could not save'); return; }
    const counter = document.getElementById('sample-count');
    if (counter && cb.dataset.field === 'in_sample') counter.textContent = (+counter.textContent + (cb.checked ? 1 : -1));
  }));

  // project board drag & drop
  document.querySelectorAll('.pcard[draggable]').forEach((c) => {
    c.addEventListener('dragstart', (e) => { e.dataTransfer.setData('text/plain', c.dataset.id); });
  });
  document.querySelectorAll('.col[data-status]').forEach((col) => {
    col.addEventListener('dragover', (e) => { e.preventDefault(); col.classList.add('drop'); });
    col.addEventListener('dragleave', () => col.classList.remove('drop'));
    col.addEventListener('drop', async (e) => {
      e.preventDefault(); col.classList.remove('drop');
      const id = e.dataTransfer.getData('text/plain');
      const card = document.querySelector(`.pcard[data-id="${id}"]`);
      const fd = new FormData(); fd.append('status', col.dataset.status);
      const r = await fetch(`/projects/${id}/status`, { method: 'POST', body: fd, headers: { 'x-requested-with': 'fetch' } });
      if (r.ok && card) {
        col.appendChild(card);
        document.querySelectorAll('.col[data-status]').forEach((c) => { c.querySelector('.cnt').textContent = c.querySelectorAll('.pcard').length; });
      }
    });
  });

  // poll a background job and reload when it finishes
  document.querySelectorAll('[data-poll]').forEach((el) => {
    const url = el.dataset.poll;
    const tick = async () => {
      try {
        const j = await (await fetch(url)).json();
        if (j.running) { setTimeout(tick, 3000); } else { window.location.reload(); }
      } catch (e) { setTimeout(tick, 5000); }
    };
    setTimeout(tick, 3000);
  });

  // inline autosave (quarterly tracker): any change inside <form data-autosave> posts the form in the background
  document.querySelectorAll('form[data-autosave]').forEach((form) => {
    form.addEventListener('submit', (e) => e.preventDefault());
    form.addEventListener('change', async (e) => {
      const r = await fetch(form.getAttribute('action'), {
        method: 'POST', body: new FormData(form), headers: { 'x-requested-with': 'fetch' },
      });
      if (!r.ok) { alert('Could not save - please refresh the page'); return; }
      const sel = e.target;
      const row = form.closest('tr');
      const setStage = (idx, name) => {
        if (!row) return;
        row.querySelectorAll('[data-stagebar] i').forEach((seg, i) => seg.classList.toggle('on', i <= idx));
        const s = row.querySelector('select[name=stage]');
        if (name && s) s.value = name;
      };
      if (form.hasAttribute('data-reload')) { window.location.reload(); return; }
      if (sel.name === 'stage') {
        const j = await r.json();
        setStage(j.index);
        const c = row && row.querySelector('[data-closed]');
        if (c) c.textContent = j.closed_on;
        if (row) row.classList.toggle('closed', sel.value === 'Closed');
      }
      if (sel.name === 'analyst_ids') {
        const j = await r.json();
        const sum = form.closest('details').querySelector('[data-analysts]');
        sum.innerHTML = j.names.length
          ? j.names.map((n) => `<span class="chip">${escapeHtml(n)}</span>`).join('')
          : '<span class="btn sm">Assign</span>';
        if (j.stage) setStage(j.index, j.stage);
      }
      const tick = document.createElement('span');
      tick.className = 'saved-tick'; tick.textContent = '✓ saved';
      form.appendChild(tick); setTimeout(() => tick.remove(), 1500);
    });
  });
  // close analyst pickers when clicking elsewhere
  document.addEventListener('click', (e) => {
    document.querySelectorAll('details.pick[open]').forEach((d) => { if (!d.contains(e.target)) d.removeAttribute('open'); });
  });
  // file inputs that upload as soon as files are chosen
  document.querySelectorAll('input[data-autosubmit]').forEach((inp) => inp.addEventListener('change', () => {
    if (!inp.files.length) return;
    const lbl = inp.closest('label');
    inp.form.submit();  // submit first: the input must stay inside the form
    lbl.firstChild.nodeValue = 'Uploading ' + inp.files.length + ' file(s)…';
  }));

  // cloud document search on an idea's page (Google Drive + Microsoft 365)
  const cbtn = document.getElementById('cloud-search');
  if (cbtn) {
    const box = document.getElementById('cloud-results');
    const qin = document.getElementById('cloud-q');
    const pid = cbtn.dataset.pid;
    const run = async () => {
      box.innerHTML = '<div class="hint">Searching your drives…</div>';
      const r = await fetch(`/ideas/${pid}/cloud-search?q=${encodeURIComponent(qin.value)}`);
      const j = await r.json();
      if (j.error) { box.innerHTML = `<div class="warn-box">${escapeHtml(j.error)}</div>`; return; }
      if (!j.results.length) { box.innerHTML = '<div class="hint">No files found for that name.</div>'; return; }
      box.innerHTML = '<div class="scroll" style="max-height:320px">' + j.results.map((f, i) =>
        `<label class="check" style="display:flex;align-items:flex-start;margin-bottom:6px">
           <input type="checkbox" data-i="${i}" ${f.attached ? 'disabled checked' : ''}>
           <span><a href="${escapeHtml(f.url)}" target="_blank" rel="noopener">${escapeHtml(f.name)}</a>
           <small class="muted"> · ${f.kind === 'gdrive' ? 'Google Drive' : 'OneDrive / SharePoint'}${f.modified ? ' · ' + escapeHtml(f.modified.slice(0, 10)) : ''}${f.attached ? ' · already linked' : ''}</small></span></label>`).join('') +
        '</div><button class="btn primary sm" id="cloud-attach" type="button">Link selected to this idea</button>';
      document.getElementById('cloud-attach').addEventListener('click', async () => {
        const files = [...box.querySelectorAll('input[data-i]:checked:not(:disabled)')].map((c) => j.results[+c.dataset.i]);
        if (!files.length) return;
        const a = await fetch(`/ideas/${pid}/cloud-attach`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ files }) });
        if (a.ok) window.location.hash = 'documents', window.location.reload();
      });
    };
    cbtn.addEventListener('click', run);
    qin.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); run(); } });
  }

  // event Shortlist / Select / Undo: save in the background and swap only that row's buttons (page keeps its place)
  document.addEventListener('submit', async (e) => {
    const form = e.target;
    if (!form.matches('form[data-inplace]')) return;
    e.preventDefault();
    const btn = e.submitter;
    const fd = new FormData(form);
    if (btn && btn.name) fd.append(btn.name, btn.value);
    form.querySelectorAll('button').forEach((b) => { b.disabled = true; });
    try {
      const r = await fetch(form.getAttribute('action'), { method: 'POST', body: fd, headers: { 'x-requested-with': 'fetch' } });
      if (!r.ok) throw new Error(r.status);
      const j = await r.json();
      const cell = form.closest('[data-actions]');
      if (cell && j.html) cell.innerHTML = j.html;
      const row = cell && cell.closest('tr');
      if (row && btn) row.className = 'st-' + btn.value.toLowerCase().replace(/ /g, '-');
    } catch (err) {
      form.querySelectorAll('button').forEach((b) => { b.disabled = false; });
      alert('Could not save - please refresh the page');
    }
  });

  // tabs inside a card: <div data-tabs><button data-tab="paneId"> … and <div data-pane="paneId">; #team opens that tab
  document.querySelectorAll('[data-tabs]').forEach((bar) => {
    const card = bar.closest('.card') || document;
    const show = (id) => {
      bar.querySelectorAll('[data-tab]').forEach((b) => b.classList.toggle('on', b.dataset.tab === id));
      card.querySelectorAll('[data-pane]').forEach((p) => { p.hidden = p.dataset.pane !== id; });
      try { localStorage.setItem('sb-tab-' + (card.id || 'x'), id); } catch (e) { /* private mode */ }
    };
    bar.querySelectorAll('[data-tab]').forEach((b) => b.addEventListener('click', () => show(b.dataset.tab)));
    let start = null;
    if (location.hash === '#team') start = 'pane-team';
    else { try { start = localStorage.getItem('sb-tab-' + (card.id || 'x')); } catch (e) { start = null; } }
    if (start && bar.querySelector(`[data-tab="${start}"]`)) show(start);
  });

  // filter forms auto-submit on select change
  document.querySelectorAll('form.filters select').forEach((s) => s.addEventListener('change', () => s.form.submit()));

  // simple client-side filter for long checkbox lists
  document.querySelectorAll('input[data-filter-list]').forEach((inp) => inp.addEventListener('input', () => {
    const q = inp.value.toLowerCase();
    document.querySelectorAll(`#${inp.dataset.filterList} .check`).forEach((l) => {
      l.style.display = l.textContent.toLowerCase().includes(q) ? '' : 'none';
    });
  }));
})();

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// Shared Leaflet map builder used by company page and the all-companies map
window.SBMap = {
  create(elId) {
    const map = L.map(elId, { scrollWheelZoom: true }).setView([22.5, 79], 5);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19, attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map);
    return map;
  },
  colors: ['#0e7c66', '#2563eb', '#b45309', '#6d28d9', '#c0392b', '#0891b2', '#be185d', '#4d7c0f', '#7c2d12', '#334155'],
  marker(p, color) {
    const sample = p.sample;
    return L.circleMarker([p.lat, p.lng], {
      radius: sample ? 8 : 6, color: sample ? '#111827' : '#fff', weight: sample ? 2.5 : 1.5,
      fillColor: color || '#0e7c66', fillOpacity: .9,
    });
  },
  popup(p) {
    const gm = `https://www.google.com/maps/search/?api=1&query=${p.lat},${p.lng}`;
    return `<b>${escapeHtml(p.name)}</b>` +
      (p.company ? `<br><a href="/companies/${p.company_id}">${escapeHtml(p.company)}</a>` : '') +
      `<br><small>${escapeHtml(p.kind || '')}${p.sample ? ' &middot; <b>in sample</b>' : ''}${p.quality && p.quality !== 'exact' && p.quality !== 'source' && p.quality !== 'manual' ? ' &middot; approx. location' : ''}</small>` +
      (p.address ? `<br>${escapeHtml(p.address)}` : '') +
      (p.phone ? `<br>&#9742; <a href="tel:${escapeHtml(p.phone.split(',')[0].replace(/[^\d+]/g, ''))}">${escapeHtml(p.phone)}</a>` : '') +
      (p.rating ? `<br>&#9733; ${p.rating} (${p.reviews || 0} reviews)` : '') +
      `<br><a href="${gm}" target="_blank" rel="noopener">Open in Google Maps</a>`;
  },
};
