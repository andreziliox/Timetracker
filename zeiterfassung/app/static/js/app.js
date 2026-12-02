const IDLE_DELAY_MS = 7000;
const AFTER_BOOKING_DELAY_MS = 4000;
const STATUS_POLL_MS = 700;
const TIMER_TICK_MS = 1000;

let currentEmployeeId = null;
let currentState = 'idle';
let resetTimer = null;
let statusRequestInProgress = false;
let bookingInProgress = false;
let lastHandledStatusAt = '';

let lastBookings = [];
let liveTimerInterval = null;

// Vom Server: welche Knöpfe gerade sinnvoll sind und Tagessoll
let allowedActions = null;
let workState = null;
let sollMinutes = 0;
let absenceToday = null;
let buttonsLocked = false;

function $(id) {
  return document.getElementById(id);
}

function updateClock() {
  const clock = $('clock');
  if (!clock) return;

  clock.textContent = new Date().toLocaleTimeString('de-DE', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  });
}

function setVisible(id, visible) {
  const element = $(id);
  if (element) element.classList.toggle('hidden', !visible);
}

function setMessage(text = '', type = '') {
  const element = $('message');
  if (!element) return;

  element.textContent = text;
  element.className = `message ${type}`.trim();
}

function setButtonsDisabled(disabled) {
  buttonsLocked = disabled;
  applyButtonState();
}

// Nur die Knöpfe freigeben, die im aktuellen Zustand Sinn ergeben
function applyButtonState() {
  document.querySelectorAll('[data-action]').forEach(button => {
    const notAllowed = allowedActions && !allowedActions.includes(button.dataset.action);
    button.disabled = buttonsLocked || notAllowed;
    button.classList.toggle('not-allowed', Boolean(notAllowed));
  });
  const pauseLabel = $('pause-label');
  if (pauseLabel) pauseLabel.textContent = workState === 'pause' ? 'Pause Ende' : 'Pause';
}

function formatHM(minutes) {
  const safe = Math.max(0, Math.round(minutes));
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, '0')} h`;
}

// Kurzer Hinweis unter der Begrüßung: Zustand und Restzeit bis zum Soll
function renderInstruction(workMinutes) {
  const element = $('instruction');
  if (!element) return;

  if (absenceToday && absenceToday.half_day === 'full') {
    element.textContent = absenceToday.absence_type === 'sick'
      ? 'Du bist heute krankgemeldet. Gute Besserung!'
      : 'Du hast heute Urlaub eingetragen.';
    return;
  }
  if (!workState) {
    element.textContent = 'Was möchtest du buchen?';
    return;
  }
  if (workState === 'out') {
    element.textContent = sollMinutes > 0
      ? `Heute geplant: ${formatHM(sollMinutes)}`
      : 'Was möchtest du buchen?';
    return;
  }
  if (workState === 'pause') {
    element.textContent = 'Du bist gerade in der Pause.';
    return;
  }
  if (workState === 'left') {
    element.textContent = 'Du hast dich heute schon abgemeldet.';
    return;
  }
  if (sollMinutes > 0) {
    const rest = sollMinutes - workMinutes;
    element.textContent = rest > 0
      ? `Noch ${formatHM(rest)} bis zum Tagessoll`
      : `Tagessoll erreicht (+${formatHM(-rest)})`;
  } else {
    element.textContent = 'Was möchtest du buchen?';
  }
}

async function resetKioskState() {
  try {
    await fetch('/api/kiosk/reset', {
      method: 'POST',
      cache: 'no-store'
    });
  } catch {
    // Der Bildschirm wird trotzdem lokal zurückgesetzt.
  }
}

function stopLiveTimer() {
  if (liveTimerInterval) {
    clearInterval(liveTimerInterval);
    liveTimerInterval = null;
  }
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

function calculateTimes(bookings) {
  let workStart = null;
  let pauseStart = null;
  let workMinutes = 0;
  let pauseMinutes = 0;
  let isWorkingNow = false;

  for (const booking of bookings) {
    const time = new Date(booking.created_at);
    if (Number.isNaN(time.getTime())) continue;

    if (booking.action === 'Kommen') {
      workStart = time;
      isWorkingNow = true;
    } else if (booking.action === 'Pause Beginn' && workStart) {
      workMinutes += (time - workStart) / 60000;
      pauseStart = time;
      workStart = null;
      isWorkingNow = false;
    } else if (booking.action === 'Pause Ende' && pauseStart) {
      pauseMinutes += (time - pauseStart) / 60000;
      pauseStart = null;
      workStart = time;
      isWorkingNow = true;
    } else if (booking.action === 'Gehen') {
      if (workStart) {
        workMinutes += (time - workStart) / 60000;
        workStart = null;
      }
      if (pauseStart) {
        pauseMinutes += (time - pauseStart) / 60000;
        pauseStart = null;
      }
      isWorkingNow = false;
    }
  }

  if (workStart) {
    workMinutes += (Date.now() - workStart.getTime()) / 60000;
  }
  if (pauseStart) {
    pauseMinutes += (Date.now() - pauseStart.getTime()) / 60000;
  }

  return { workMinutes, pauseMinutes, isWorkingNow };
}

function renderLiveTimer() {
  const liveEl = $('live-timer');
  const pauseEl = $('pause-timer');
  if (!liveEl || !pauseEl) return;

  const { workMinutes, pauseMinutes, isWorkingNow } = calculateTimes(lastBookings);

  liveEl.textContent = formatHoursMinutes(workMinutes);
  liveEl.classList.toggle('paused', !isWorkingNow);

  pauseEl.textContent = `Pause ${formatMinutes(pauseMinutes)}`;
  renderInstruction(workMinutes);
}

function startLiveTimer() {
  stopLiveTimer();
  renderLiveTimer();
  liveTimerInterval = setInterval(renderLiveTimer, TIMER_TICK_MS);
}

function formatTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '--:--';

  return date.toLocaleTimeString('de-DE', {
    hour: '2-digit',
    minute: '2-digit'
  });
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

async function loadTodayLog(employeeId) {
  try {
    const response = await fetch(`/api/kiosk/today/${employeeId}`, {
      cache: 'no-store'
    });
    const data = await response.json();

    if (!response.ok) {
      allowedActions = null;
      applyButtonState();
      setMessage(data.detail || 'Tageslog konnte nicht geladen werden.', 'error');
      return;
    }

    allowedActions = data.allowed_actions || null;
    workState = data.state || null;
    sollMinutes = data.soll_minutes || 0;
    absenceToday = data.absence || null;
    applyButtonState();

    const list = $('booking-list');
    if (!list) return;

    list.innerHTML = '';
    const bookings = data.bookings || [];
    lastBookings = bookings;

    // Anzahl der Einträge an CSS übergeben → Schriftgröße passt sich an
    list.style.setProperty('--log-count', String(bookings.length));

    if (bookings.length === 0) {
      const empty = document.createElement('li');
      empty.className = 'empty-log';
      empty.textContent = 'Heute noch keine Buchungen.';
      list.appendChild(empty);
    } else {
      [...bookings].reverse().forEach(booking => {
        const item = document.createElement('li');
        item.className = 'booking-item';

        const time = document.createElement('time');
        time.textContent = formatTime(booking.created_at);

        const label = document.createElement('span');
        label.textContent = actionLabel(booking.action);

        item.append(time, label);
        list.appendChild(item);
      });

      list.scrollTop = 0;
    }

    startLiveTimer();
  } catch {
    allowedActions = null;
    applyButtonState();
    setMessage('Backend ist nicht erreichbar.', 'error');
  }
}

function resetDayInfo(waitForServer) {
  // Bis der Tageslog da ist, keine Knöpfe freigeben (verhindert Fehlbuchungen)
  allowedActions = waitForServer ? [] : null;
  workState = null;
  sollMinutes = 0;
  absenceToday = null;
}

function showIdle() {
  currentEmployeeId = null;
  currentState = 'idle';
  bookingInProgress = false;
  clearTimeout(resetTimer);
  stopLiveTimer();
  lastBookings = [];
  resetDayInfo(false);

  setVisible('welcome-panel', true);
  setVisible('employee-panel', false);
  setVisible('day-panel', false);
  setMessage('');
  setButtonsDisabled(false);

  const title = $('status-title');
  const text = $('status-text');
  if (title) title.textContent = 'Bitte Chip vorhalten';
  if (text) text.textContent = 'Halte deinen NFC-Chip kurz vor den Leser.';
}

function showEmployee(employee) {
  if (!employee || !employee.employee_id) return;

  clearTimeout(resetTimer);
  currentEmployeeId = Number(employee.employee_id);
  currentState = 'employee_detected';
  bookingInProgress = false;
  resetDayInfo(true);

  setVisible('welcome-panel', false);
  setVisible('employee-panel', true);
  setVisible('day-panel', true);
  setMessage('');
  setButtonsDisabled(false);

  const greeting = $('greeting');
  if (greeting) greeting.textContent = `Hallo ${employee.employee_name}`;

  loadTodayLog(currentEmployeeId);
  scheduleReset();
}

function scheduleReset(delay = IDLE_DELAY_MS) {
  clearTimeout(resetTimer);
  resetTimer = setTimeout(async () => {
    showIdle();
    await resetKioskState();
  }, delay);
}

function bookedMessage(action) {
  const hour = new Date().getHours();
  if (action === 'Kommen') {
    return hour < 11 ? 'Guten Morgen! Kommen gespeichert.' : 'Willkommen! Kommen gespeichert.';
  }
  if (action === 'Gehen') return 'Gehen gespeichert. Schönen Feierabend!';
  if (action === 'Pause Beginn') return 'Pause gestartet. Guten Appetit!';
  if (action === 'Pause Ende') return 'Pause beendet. Weiter geht’s!';
  return `${actionLabel(action)} wurde gespeichert.`;
}

async function pollStatus() {
  if (statusRequestInProgress || bookingInProgress) return;
  statusRequestInProgress = true;

  try {
    const response = await fetch('/api/kiosk/status', {
      cache: 'no-store'
    });
    const status = await response.json();

    if (!response.ok) return;

    if (status.state === 'employee_detected' && status.employee_id) {
      const isNewScan = status.updated_at !== lastHandledStatusAt;
      if (isNewScan) {
        lastHandledStatusAt = status.updated_at;
        showEmployee(status);
      }
    } else if (status.state === 'unknown') {
      const isNewScan = status.updated_at !== lastHandledStatusAt;
      if (isNewScan) {
        lastHandledStatusAt = status.updated_at;
        showIdle();
        setMessage('Dieser NFC-Chip ist nicht registriert.', 'error');
        scheduleReset();
      }
    } else if (status.state === 'idle') {
      lastHandledStatusAt = '';
    }
  } catch {
    setMessage('Backend ist nicht erreichbar.', 'error');
  } finally {
    statusRequestInProgress = false;
  }
}

async function book(action) {
  if (!currentEmployeeId || bookingInProgress) {
    return;
  }

  bookingInProgress = true;
  setButtonsDisabled(true);
  clearTimeout(resetTimer);
  setMessage('Buchung wird gespeichert...');

  try {
    const response = await fetch('/api/kiosk/book', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        employee_id: currentEmployeeId,
        action
      })
    });

    const data = await response.json();

    if (!response.ok) {
      setMessage(data.detail || 'Buchung konnte nicht gespeichert werden.', 'error');
      bookingInProgress = false;
      setButtonsDisabled(false);
      scheduleReset();
      return;
    }

    setMessage(bookedMessage(data.action), 'success');
    await loadTodayLog(currentEmployeeId);
    await resetKioskState();
    bookingInProgress = false;
    // Nach der Buchung ist nichts mehr zu tun: Knöpfe sperren, schneller zurück
    setButtonsDisabled(true);
    scheduleReset(AFTER_BOOKING_DELAY_MS);
  } catch {
    setMessage('Backend ist nicht erreichbar.', 'error');
    bookingInProgress = false;
    setButtonsDisabled(false);
    scheduleReset();
  }
}

document.addEventListener('DOMContentLoaded', () => {
  updateClock();
  setInterval(updateClock, 1000);

  showIdle();
  pollStatus();
  setInterval(pollStatus, STATUS_POLL_MS);

  document.querySelectorAll('[data-action]').forEach(button => {
    button.addEventListener('click', () => book(button.dataset.action));
  });
});