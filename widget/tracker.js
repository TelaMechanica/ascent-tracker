const viewTheme = document.querySelector('#view-theme');
viewTheme.addEventListener('change', () => {
  document.documentElement.dataset.theme = viewTheme.value;
});

const statusLine = document.querySelector('#status');
const table = document.querySelector('#sources');
const body = table.querySelector('tbody');
const protocols = {cot: 'CoT', mav: 'MAVLink', crsf: 'CRSF'};

function render({state, sources, linked, pairing}) {
  document.querySelector('#count').textContent = state === 'observed' ? String(sources.length) : '—';
  const link = document.querySelector('#link');
  link.textContent = linked === true ? 'Linked · recent acknowledgment' :
    linked === false ? 'No recent acknowledgment' : 'Not reported';
  link.dataset.live = String(linked === true);
  document.querySelector('#pairing').textContent = ({
    configured: 'Configured', saved: 'Saved only', none: 'None configured',
    legacy: 'Readback unavailable on this bridge',
  })[pairing] || 'Not reported';
  document.querySelector('#feed').textContent = ({
    observed: 'Current', stale: 'Stale', waiting_for_clock: 'Waiting for clock',
  })[state] || 'Unavailable';
  document.querySelector('#aat-preview').textContent = state === 'observed' ?
    (sources.length ? sources.map(s => protocols[s.protocol]).join(' · ') : 'Waiting for Sources') :
    'Source feed unavailable';
  const visible = state === 'observed' && sources.length > 0;
  const description = visible ? '' : {
    observed: 'No sources detected',
    stale: 'Source feed is stale',
    waiting_for_clock: 'CoT requires a valid receiver clock.',
    unavailable: 'Source feed unavailable',
  }[state] || 'Source feed unavailable';
  if (statusLine.textContent !== description) statusLine.textContent = description;
  statusLine.hidden = visible;
  table.hidden = !visible;
  body.replaceChildren(...(visible ? sources.map(source => {
    const row = document.createElement('tr');
    for (const value of [source.name, protocols[source.protocol], source.last_seen_seconds + ' s']) {
      row.insertCell().textContent = value;
    }
    return row;
  }) : []));
}

async function refresh() {
  try {
    if (window.parent !== window) {
      const result = await homeRequest('status');
      if (result?.ok !== true) throw new Error('Receiver unavailable');
      render(result);
      return;
    }
    const response = await fetch('/status', {signal: AbortSignal.timeout(3000)});
    if (!response.ok) throw new Error('Status request failed');
    render(await response.json());
  } catch {
    render({state: 'unavailable', sources: []});
  } finally {
    setTimeout(refresh, homeParentOrigin ? 3000 : 1000);
  }
}

const theme = document.querySelector('#aat-theme');
const preview = document.querySelector('#aat-preview');
function updatePreview() {
  preview.dataset.theme = theme.value;
}
theme.addEventListener('change', updatePreview);
updatePreview();

const flashForm = document.querySelector('#aat-flash');
const flashControls = flashForm.querySelector('fieldset');
const flashStatus = document.querySelector('#aat-flash-status');
const target = document.querySelector('#aat-target');

async function checkFlashAvailability() {
  try {
    const response = await fetch('/aat/flash', {signal: AbortSignal.timeout(3000)});
    if (!response.ok) return;
    const info = await response.json();
    if (!info.available) return;
    document.querySelector('#aat-image').textContent = info.image_name;
    flashForm.hidden = false;
  } catch {
    // The source view remains available with older or read-only servers.
  }
}

flashForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (flashControls.disabled) return;
  const fields = Object.fromEntries(new FormData(flashForm));
  fields.model = target.value;
  flashControls.disabled = true;
  flashStatus.textContent = 'Backing up and flashing the selected CrowPanel…';
  try {
    const response = await fetch('/aat/flash', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(fields),
    });
    if (!response.ok) {
      flashStatus.textContent = ({
        400: 'The selected CrowPanel or firmware could not be verified.',
        409: 'A firmware write is already in progress.',
      })[response.status] || 'Flash failed. Check the recovery folder.';
      return;
    }
    const receipt = await response.json();
    flashStatus.textContent = receipt.readback_verified && receipt.reset_requested
      ? 'Firmware readback verified. Board reset requested.'
      : 'Firmware result could not be verified.';
  } catch {
    flashStatus.textContent = 'Flash status unavailable. Check the recovery folder before retrying.';
  } finally {
    flashControls.disabled = false;
  }
});

checkFlashAvailability();


const buildPanel = document.querySelector('#aat-build');
const buildButton = document.querySelector('#aat-build-candidate');
const buildStatus = document.querySelector('#aat-build-status');
fetch('/aat/build').then(response => response.json()).then(result => {
  buildPanel.hidden = result.available !== true;
}).catch(() => { buildPanel.hidden = true; });
buildButton.addEventListener('click', async () => {
  buildButton.disabled = true;
  buildStatus.textContent = 'Building CrowPanel application…';
  try {
    const response = await fetch('/aat/build', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    if (!response.ok) {
      buildStatus.textContent = response.status === 409
        ? 'Another CrowPanel operation is active. Try again after it completes.'
        : 'Build failed. Check the local build output.';
      return;
    }
    const candidate = await response.json();
    buildStatus.textContent = `Candidate verified offline. SHA-256 ${candidate.sha256}. Flash approval is required.`;
  } catch {
    buildStatus.textContent = 'Build result unavailable. Check the local build output.';
  } finally {
    buildButton.disabled = false;
  }
});

// Embedded use is restricted by the host bootstrap CSP to its AC parent.
const homeControls = document.querySelector('#home-controls');
const homeValue = document.querySelector('#home-elevation');
const homeUnit = document.querySelector('#home-unit');
const homeSaved = document.querySelector('#home-saved');
const homeResult = document.querySelector('#home-result');
let homeParentOrigin = null;
let homeRevision = null;
let lastHomeMetres = null;
let draftHomeMetres = null;
const pendingHome = new Map();

window.addEventListener('message', event => {
  if (!homeParentOrigin || event.origin !== homeParentOrigin || event.source !== window.parent) return;
  const data = event.data;
  if (data?.type === 'ascent:tracker:reset') {
    for (const pending of pendingHome.values()) {
      clearTimeout(pending.timer);
      pending.resolve(null);
    }
    pendingHome.clear();
    render({state: 'unavailable', sources: []});
    homeValue.value = '';
    lastHomeMetres = draftHomeMetres = null;
    homeResult.textContent = '';
    showHome(null);
    return;
  }
  if (data?.type === 'ascent:widget:presentation' && ['day', 'night'].includes(data.theme)) {
    viewTheme.value = document.documentElement.dataset.theme = data.theme;
    return;
  }
  if (!data || data.type !== 'ascent:tracker:home:result' || typeof data.requestId !== 'string') return;
  const pending = pendingHome.get(data.requestId);
  if (pending) { pendingHome.delete(data.requestId); clearTimeout(pending.timer); pending.resolve(data.result); }
});
function homeRequest(action, fields = {}) {
  if (!homeParentOrigin || window.parent === window) return Promise.reject(new Error('Unavailable'));
  const requestId = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pendingHome.delete(requestId); reject(new Error('Timeout')); }, action === 'status' ? 10000 : 30000);
    pendingHome.set(requestId, {resolve, timer});
    window.parent.postMessage({type: 'ascent:tracker:home', requestId, action, ...fields}, homeParentOrigin);
  });
}
function displayHomeDraft() {
  homeValue.value = draftHomeMetres === null ? ''
    : (homeUnit.value === 'ft' ? draftHomeMetres / 0.3048 : draftHomeMetres).toFixed(2);
}
function showHome(state) {
  if (!state || state.ok !== true || typeof state.revision !== 'string' || !state.revision) {
    homeRevision = null; homeControls.disabled = true;
    homeSaved.textContent = 'Home elevation is unavailable. Connect a supported receiver and refresh.';
    return false;
  }
  if (state.home_msl_m !== null && (typeof state.home_msl_m !== 'number' || !Number.isFinite(state.home_msl_m))) {
    homeRevision = null; homeControls.disabled = true;
    homeSaved.textContent = 'The receiver home elevation could not be read.';
    return false;
  }
  homeRevision = state.revision;
  lastHomeMetres = state.home_msl_m;
  const mode = state.geoid_mode === 'egm96' ? 'EGM96 geoid' : state.geoid_mode === 'fixed' ? 'fixed geoid offset' : 'geoid mode not set';
  homeSaved.textContent = lastHomeMetres === null ? `No saved home elevation · ${mode}`
    : `Saved on selected receiver: ${lastHomeMetres.toFixed(2)} m MSL · ${mode}`;
  homeControls.disabled = false;
  draftHomeMetres = lastHomeMetres;
  displayHomeDraft();
  return true;
}
async function refreshHome() {
  try { showHome(await homeRequest('read')); }
  catch { showHome(null); }
}
homeValue.addEventListener('input', () => {
  const value = Number(homeValue.value);
  draftHomeMetres = homeValue.value && Number.isFinite(value)
    ? (homeUnit.value === 'ft' ? value * 0.3048 : value) : null;
});
homeUnit.addEventListener('change', displayHomeDraft);
document.querySelector('#home-refresh').addEventListener('click', refreshHome);
async function applyHome() {
  if (homeControls.disabled) return;
  const metres = draftHomeMetres;
  if (!Number.isFinite(metres) || Math.abs(metres) > 100000 || !homeRevision) {
    homeResult.textContent = 'Enter a valid elevation and refresh the receiver setting.'; return;
  }
  homeControls.disabled = true;
  homeResult.textContent = 'Applying and reading back the receiver setting…';
  try {
    const state = await homeRequest('set', {home_msl_m: metres, revision: homeRevision});
    if (!state || state.readback_verified !== true || !showHome(state)) {
      homeResult.textContent = 'The receiver setting could not be verified. Refresh to check it.';
      await refreshHome(); return;
    }
    homeResult.textContent = 'Home elevation applied and verified on the receiver.';
  } catch {
    homeResult.textContent = 'The result is unavailable. Refresh the receiver setting to check it.';
    await refreshHome();
  }
}
document.querySelector('#home-apply').addEventListener('click', applyHome);
homeValue.addEventListener('keydown', event => {
  if (event.key === 'Enter') {
    event.preventDefault();
    return applyHome();
  }
});
try {
  const parent = new URL(document.referrer);
  if (window.parent !== window && parent.protocol === 'http:' && parent.hostname === '127.0.0.1' &&
      /^\d{1,5}$/.test(parent.port)) homeParentOrigin = parent.origin;
} catch { /* Standalone or an older host. */ }
if (homeParentOrigin) {
  document.documentElement.dataset.embedded = 'true';
  document.querySelector('#station').hidden = false;
}
refreshHome().finally(refresh);
