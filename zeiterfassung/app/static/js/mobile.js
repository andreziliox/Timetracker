(function () {
  const employeeId = window.MOBILE_EMPLOYEE_ID;
  const slug = window.MOBILE_SLUG;
  const TIMER_TICK_MS = 1000;

  let lastBookings = [];
  let liveTimerInterval = null;
  let bookingInProgress = false;

  function $(id) { return document.getElementById(id); }

  // Sitzung abgelaufen -> zur Anmeldung
  const _fetch = window.fetch.bind(window);
  async function fetch(url, options) {
    const res = await _fetch(url, options);
    if (res.status === 401) {
      window.location.href = '/login?next=' + encodeURIComponent(window.location.pathname);
      throw new Error('login');
    }
    return res;
  }

  function updateClock() {
    const clock = $('clock');
    if (!clock) return;
    clock.textContent = new Date().toLocaleTimeString('de-DE', {
      hour: '2-digit', minute: '2-digit', second: '2-digit'
    });
  }

  function formatHoursMinutes(minutes) {
    const safe = Math.max(0, Math.floor(minutes));
    const hours = Math.floor(safe / 60);
    const remainder = safe % 60;
    const h = hours === 1 ? 'Stunde' : 'Stunden';
    const m = remainder === 1 ? 'Minute' : 'Minuten';
    return `${hours} ${h} ${remainder} ${m}`;
  }

  function formatMinutes(minutes) {
    const safe = Math.max(0, Math.floor(minutes));
    return `${safe} ${safe === 1 ? 'Minute' : 'Minuten'}`;
  }

  function formatTime(value) {
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return '--:--';
    return d.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' });
  }

  function actionLabel(action) {
    const labels = {
      'Kommen': 'Kommen',
      'Pause Beginn': 'Pause begonnen',
      'Pause Ende': 'Pause beendet',
      'Gehen': 'Gehen'
    };
    return labels[action] || action;
  }

  function calculateTimes(bookings) {
    let workStart = null, pauseStart = null;
    let workMinutes = 0, pauseMinutes = 0;
    let isWorkingNow = false;

    for (const b of bookings) {
      const t = new Date(b.created_at);
      if (Number.isNaN(t.getTime())) continue;
      const a = b.action;

      if (a === 'Kommen') { workStart = t; isWorkingNow = true; }
      else if (a === 'Pause Beginn' && workStart) {
        workMinutes += (t - workStart) / 60000;
        pauseStart = t; workStart = null; isWorkingNow = false;
      } else if (a === 'Pause Ende' && pauseStart) {
        pauseMinutes += (t - pauseStart) / 60000;
        pauseStart = null; workStart = t; isWorkingNow = true;
      } else if (a === 'Gehen') {
        if (workStart) { workMinutes += (t - workStart) / 60000; workStart = null; }
        if (pauseStart) { pauseMinutes += (t - pauseStart) / 60000; pauseStart = null; }
        isWorkingNow = false;
      }
    }
    if (workStart) workMinutes += (Date.now() - workStart.getTime()) / 60000;
    if (pauseStart) pauseMinutes += (Date.now() - pauseStart.getTime()) / 60000;
    return { workMinutes, pauseMinutes, isWorkingNow };
  }

  function renderTimers() {
    const liveEl = $('live-timer');
    const pauseEl = $('pause-timer');
    if (!liveEl || !pauseEl) return;
    const { workMinutes, pauseMinutes } = calculateTimes(lastBookings);
    liveEl.textContent = formatHoursMinutes(workMinutes);
    pauseEl.textContent = `Pause ${formatMinutes(pauseMinutes)}`;
  }

  function startTimer() {
    if (liveTimerInterval) clearInterval(liveTimerInterval);
    renderTimers();
    liveTimerInterval = setInterval(renderTimers, TIMER_TICK_MS);
  }

  function setMessage(text, type) {
    const el = $('message');
    if (!el) return;
    el.textContent = text || '';
    el.className = 'm-message ' + (type || '');
  }

  // Vom Server: welche Knöpfe im aktuellen Zustand sinnvoll sind
  let allowedActions = null;
  let workState = null;
  let buttonsLocked = false;

  function setButtonsDisabled(disabled) {
    buttonsLocked = disabled;
    applyButtonState();
  }

  function applyButtonState() {
    document.querySelectorAll('[data-action]').forEach(b => {
      const notAllowed = allowedActions && !allowedActions.includes(b.dataset.action);
      b.disabled = buttonsLocked || notAllowed;
      b.classList.toggle('not-allowed', Boolean(notAllowed));
    });
    const pauseLabel = $('pause-label');
    if (pauseLabel) pauseLabel.textContent = workState === 'pause' ? 'Pause Ende' : 'Pause';
    const status = $('status');
    if (status && workState) {
      status.textContent = {
        out: 'Noch nicht eingestempelt.',
        working: 'Du bist eingestempelt.',
        pause: 'Du bist in der Pause.',
        left: 'Du hast dich heute abgemeldet.'
      }[workState] || 'Bereit.';
    }
  }

  function renderBookings(bookings) {
    const list = $('booking-list');
    if (!list) return;
    list.innerHTML = '';
    if (!bookings.length) {
      const li = document.createElement('li');
      li.className = 'm-muted';
      li.textContent = 'Heute noch keine Buchungen.';
      list.appendChild(li);
      return;
    }
    [...bookings].reverse().forEach(b => {
      const li = document.createElement('li');
      li.className = 'm-list-item';
      const time = document.createElement('time');
      time.textContent = formatTime(b.created_at);
      const label = document.createElement('span');
      label.textContent = actionLabel(b.action);
      li.append(time, label);
      // Pausenzeiten von heute darf der Mitarbeiter selbst korrigieren
      if (b.action === 'Pause Beginn' || b.action === 'Pause Ende') {
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.className = 'm-edit-btn';
        edit.textContent = 'Ändern';
        edit.addEventListener('click', () => openPauseEditor(b));
        li.appendChild(edit);
      }
      list.appendChild(li);
    });
  }

  /* ---------- Pause korrigieren (kleines Popup) ---------- */
  function showDialog(html) {
    closeDialog();
    const overlay = document.createElement('div');
    overlay.className = 'm-overlay';
    overlay.id = 'm-overlay';
    overlay.innerHTML = `<div class="m-dialog" role="dialog" aria-modal="true">${html}</div>`;
    overlay.addEventListener('click', e => { if (e.target === overlay) closeDialog(); });
    document.body.appendChild(overlay);
    return overlay;
  }

  function closeDialog() {
    const o = $('m-overlay');
    if (o) o.remove();
  }

  function openPauseEditor(booking, presetTime) {
    const overlay = showDialog(
      `<h3>${actionLabel(booking.action)} ändern</h3>` +
      `<label class="m-dlg-label" for="m-pause-time">Uhrzeit</label>` +
      `<input type="time" id="m-pause-time" class="m-dlg-input" value="${presetTime || formatTime(booking.created_at)}">` +
      `<p class="m-dlg-msg" id="m-dlg-msg"></p>` +
      `<div class="m-dlg-actions">` +
      `<button type="button" class="m-dlg-btn m-dlg-cancel" id="m-dlg-cancel">Abbrechen</button>` +
      `<button type="button" class="m-dlg-btn m-dlg-ok" id="m-dlg-save">Speichern</button>` +
      `</div>`
    );
    overlay.querySelector('#m-dlg-cancel').addEventListener('click', closeDialog);
    overlay.querySelector('#m-dlg-save').addEventListener('click', () => {
      const value = overlay.querySelector('#m-pause-time').value;
      savePause(booking, value, false);
    });
    overlay.querySelector('#m-pause-time').focus();
  }

  async function savePause(booking, time, confirmed) {
    const msg = $('m-dlg-msg');
    if (!time) { if (msg) msg.textContent = 'Bitte eine Uhrzeit wählen.'; return; }
    try {
      const res = await fetch(`/api/mobile/${encodeURIComponent(slug)}/bookings/${booking.id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ time, confirm_long_pause: confirmed })
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 409 && data.needs_confirmation) {
        confirmLongPause(booking, time, data.detail);
        return;
      }
      if (!res.ok) {
        const m = $('m-dlg-msg');
        if (m) m.textContent = data.detail || 'Speichern fehlgeschlagen.';
        return;
      }
      closeDialog();
      setMessage('Pause geändert.', 'success');
      await loadToday();
    } catch {
      const m = $('m-dlg-msg');
      if (m) m.textContent = 'Backend nicht erreichbar.';
    }
  }

  function confirmLongPause(booking, time, text) {
    const overlay = showDialog(
      `<h3>⚠ Bitte prüfen</h3>` +
      `<p>${text}</p>` +
      `<p class="m-dlg-msg" id="m-dlg-msg"></p>` +
      `<div class="m-dlg-actions">` +
      `<button type="button" class="m-dlg-btn m-dlg-cancel" id="m-dlg-back">Zurück</button>` +
      `<button type="button" class="m-dlg-btn m-dlg-ok" id="m-dlg-confirm">Ja, stimmt so</button>` +
      `</div>`
    );
    overlay.querySelector('#m-dlg-back').addEventListener('click', () => openPauseEditor(booking, time));
    overlay.querySelector('#m-dlg-confirm').addEventListener('click', () => savePause(booking, time, true));
  }

  async function loadToday() {
    try {
      const res = await fetch(`/api/mobile/${encodeURIComponent(slug)}/today`, { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok) {
        setMessage(data.detail || 'Konnte Tageslog nicht laden.', 'error');
        return;
      }
      lastBookings = data.bookings || [];
      allowedActions = data.allowed_actions || null;
      workState = data.state || null;
      applyButtonState();
      renderBookings(lastBookings);
      startTimer();
    } catch {
      setMessage('Backend nicht erreichbar.', 'error');
    }
  }

  const now = new Date();
  let viewYear = now.getFullYear();
  let viewMonth = now.getMonth() + 1;

  function shiftMonth(delta) {
    viewMonth += delta;
    if (viewMonth < 1) { viewMonth = 12; viewYear--; }
    if (viewMonth > 12) { viewMonth = 1; viewYear++; }
    loadMonth();
  }

  async function loadMonth() {
    const tbody = $('month-body');
    const summary = $('month-summary');
    if (!tbody) return;
    const isCurrent = viewYear === now.getFullYear() && viewMonth === now.getMonth() + 1;
    const next = $('month-next');
    if (next) next.disabled = isCurrent;
    try {
      const res = await fetch(
        `/api/mobile/${encodeURIComponent(slug)}/month?year=${viewYear}&month=${viewMonth}`,
        { cache: 'no-store' }
      );
      const data = await res.json();
      if (!res.ok) {
        setMessage(data.detail || 'Konnte Monat nicht laden.', 'error');
        return;
      }
      setMessage('');
      const title = $('month-title');
      if (title) title.textContent = `${data.month_name} ${data.year}`;
      const emp = data.employee;
      if (!emp) {
        tbody.innerHTML = '<tr><td colspan="5" class="m-muted">Keine Daten.</td></tr>';
        return;
      }
      // Im laufenden Monat nur bis heute rechnen, sonst zählt das Soll der Zukunft mit
      const todayIso = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
      const days = isCurrent ? emp.days.filter(d => d.date <= todayIso) : emp.days;
      const sum = key => days.reduce((s, d) => s + (d[key] || 0), 0);
      const fmt = m => {
        const sign = m < 0 ? '-' : '';
        const a = Math.abs(m);
        return `${sign}${Math.floor(a / 60)}:${String(a % 60).padStart(2, '0')} h`;
      };
      const delta = sum('work_minutes') - sum('soll_minutes');
      if (summary) {
        summary.innerHTML =
          `<span class="m-live">Ist ${fmt(sum('work_minutes'))}</span>` +
          `<span class="m-pause">Soll ${fmt(sum('soll_minutes'))}${isCurrent ? ' bis heute' : ''}</span>` +
          `<span class="${delta < 0 ? 'neg' : 'pos'}">Saldo ${delta > 0 ? '+' : ''}${fmt(delta)}</span>`;
      }
      tbody.innerHTML = '';
      emp.days.forEach(d => {
        const tr = document.createElement('tr');
        const weekend = d.weekday === 'Samstag' || d.weekday === 'Sonntag';
        if (weekend) tr.classList.add('m-weekend');
        if (d.date === todayIso) tr.classList.add('m-today');
        if (d.date > todayIso) tr.classList.add('m-future');
        const deltaClass = d.delta_minutes < 0 ? 'neg' : 'pos';
        const status = d.status ? ` <span class="m-tag">${d.status}</span>` : '';
        const warn = (d.anomalies || []).length && d.date < todayIso ? ' <span class="m-tag m-tag-warn">!</span>' : '';
        const empty = d.date > todayIso || (weekend && !d.work_minutes);
        tr.innerHTML =
          `<td>${d.date.slice(8,10)}.${d.date.slice(5,7)}. ${d.weekday.slice(0,2)}${status}${warn}</td>` +
          `<td>${d.soll_minutes ? d.soll_formatted : ''}</td>` +
          `<td>${empty ? '' : d.work_formatted}</td>` +
          `<td>${empty || !d.break_minutes ? '' : d.break_formatted}</td>` +
          `<td class="${deltaClass}">${empty ? '' : d.delta_formatted}</td>`;
        tbody.appendChild(tr);
      });
    } catch {
      setMessage('Backend nicht erreichbar.', 'error');
    }
  }

  async function book(action) {
    if (bookingInProgress) return;
    bookingInProgress = true;
    setButtonsDisabled(true);
    setMessage('Buchung wird gespeichert…');

    try {
      const res = await fetch(`/api/mobile/${encodeURIComponent(slug)}/book`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ employee_id: employeeId, action })
      });
      const data = await res.json();
      if (!res.ok) {
        setMessage(data.detail || 'Buchung fehlgeschlagen.', 'error');
      } else {
        setMessage(`${actionLabel(data.action)} wurde gespeichert.`, 'success');
        await loadToday();
      }
    } catch {
      setMessage('Backend nicht erreichbar.', 'error');
    } finally {
      bookingInProgress = false;
      setButtonsDisabled(false);
    }
  }

  async function changePassword(ev) {
    ev.preventDefault();
    const cur = $('pw-old').value, n1 = $('pw-new').value;
    if (n1 !== $('pw-new2').value) {
      setMessage('Die neuen Passwörter stimmen nicht überein.', 'error'); return;
    }
    try {
      const res = await fetch(`/api/mobile/${encodeURIComponent(slug)}/password`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ current_password: cur, new_password: n1 })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) { setMessage(data.detail || 'Ändern fehlgeschlagen.', 'error'); return; }
      ev.target.reset();
      setMessage('Passwort wurde geändert.', 'success');
    } catch (e) {
      if (e.message !== 'login') setMessage('Backend nicht erreichbar.', 'error');
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    updateClock();
    setInterval(updateClock, 1000);

    const pwForm = $('password-form');
    if (pwForm) { pwForm.addEventListener('submit', changePassword); return; }

    document.querySelectorAll('[data-action]').forEach(btn => {
      btn.addEventListener('click', () => book(btn.dataset.action));
    });

    if ($('month-body')) {
      const prev = $('month-prev');
      const next = $('month-next');
      if (prev) prev.addEventListener('click', () => shiftMonth(-1));
      if (next) next.addEventListener('click', () => shiftMonth(1));
      loadMonth();
    } else {
      loadToday();
      // Zustand aktuell halten, falls am Terminal gestempelt wurde
      setInterval(() => { if (!bookingInProgress) loadToday(); }, 60000);
    }
  });
})();