// pywebview JS bridge
const downloadList = document.getElementById('download-list');
const emptyState = document.getElementById('empty-state');
const settingsOverlay = document.getElementById('settings-overlay');

function api() { return window.pywebview.api; }

// -- Download List --
function renderDownloads(downloads) {
    const anyQueued = !!downloads && downloads.some(dl => dl.status === 'Queued');
    document.getElementById('btn-cancel-queued').classList.toggle('hidden', !anyQueued);
    if (!downloads || downloads.length === 0) {
        downloadList.classList.add('hidden');
        emptyState.classList.remove('hidden');
        return;
    }
    downloadList.classList.remove('hidden');
    emptyState.classList.add('hidden');
    downloadList.replaceChildren(...downloads.map(downloadRow));
}

// Rows are built as elements and every name is set as text, never parsed
// as HTML: file names, collection mod names and error messages come from
// Nexus and collection authors, and script in them would run with the
// window's whole API.
function el(tag, className, text) {
    const e = document.createElement(tag);
    if (className) e.className = className;
    if (text !== undefined) e.textContent = text;
    return e;
}

function statusText(dl) {
    let text = dl.status === 'Waiting' ? 'Waiting for Nexus…' : dl.status;
    if (dl.status === 'Skipped') text += ' \u00b7 already in folder';
    if (dl.status === 'Downloading') text += ' \u00b7 ' + dl.speed + ' \u00b7 ' + dl.percent + '%';
    if (dl.error) text += ' \u00b7 ' + dl.error;
    return text;
}

function actionButton(label, onClick) {
    const button = el('button', '', label);
    button.addEventListener('click', onClick);
    return button;
}

function downloadRow(dl) {
    const s = dl.status;
    const row = el('div', 'dl-item');
    row.dataset.id = dl.id;

    const top = el('div', 'row-top');
    const name = el('span', 'filename', dl.fileName);
    name.title = dl.fileName;
    top.append(name, el('span', 'meta', dl.size));

    const bar = el('div', 'progress-bar');
    const fill = el('div', 'fill');
    fill.style.width = `${Number(dl.percent) || 0}%`;
    bar.append(fill);

    const actions = el('div', 'actions');
    if (s === 'Downloading') actions.append(actionButton('Pause', () => api().pause(dl.id)));
    if (s === 'Paused') actions.append(actionButton('Resume', () => api().resume(dl.id)));
    if (['Downloading', 'Paused', 'Queued', 'Waiting'].includes(s))
        actions.append(actionButton('Cancel', () => api().cancel(dl.id)));
    if (['Done', 'Error', 'Cancelled', 'Skipped'].includes(s))
        actions.append(actionButton('Remove', () => api().remove(dl.id)));
    const bottom = el('div', 'row-bottom');
    bottom.append(el('span', 'status ' + s.toLowerCase(), statusText(dl)), actions);

    row.append(top, bar, bottom);
    return row;
}

// -- Notice: short, non-blocking confirmation under the header --
const notice = document.getElementById('notice');
let noticeTimers = [];
function showNotice(text) {
    noticeTimers.forEach(clearTimeout);
    notice.textContent = text;
    notice.classList.remove('hidden', 'fading');
    noticeTimers = [
        setTimeout(() => notice.classList.add('fading'), 4500),
        setTimeout(() => notice.classList.add('hidden'), 5000),
    ];
}

async function cancelAllQueued() {
    const n = await api().cancel_all_queued();
    showNotice(n === 0 ? 'Nothing was queued.'
        : `Cancelled ${n} queued download${n === 1 ? '' : 's'}.`);
}

// -- Meter beside the title: "Downloading N of Z", "Downloaded N of Z" once
// nothing is under way; hidden while there is nothing to count. The
// numbers come from the downloader (download_manager.tally). --
const meter = document.getElementById('meter');
function renderTally(t) {
    if (!t || !t.total) {
        meter.classList.add('hidden');
        return;
    }
    meter.textContent =
        `${t.busy ? 'Downloading' : 'Downloaded'} ${t.done} of ${t.total}`;
    meter.classList.remove('hidden');
}

// -- Backend push handlers --
window.onDownloadsUpdated = (downloads, t) => {
    renderDownloads(downloads);
    renderTally(t);
};
window.onError = (msg) => alert(msg);

// -- Choice pop-up: a package with more than one newer file. The queue is
// stopped until it is answered; Download sends the checked files, Skip
// (or Escape) none. --
const choiceOverlay = document.getElementById('choice-overlay');
let choiceId = null;
function answerChoice(answer) {
    if (choiceId === null) return;
    const id = choiceId;
    choiceId = null;
    choiceOverlay.classList.add('hidden');
    api().answer_choice(id, answer);
}
window.onChooseUpdate = (ask) => {
    choiceId = ask.id;
    document.getElementById('choice-text').textContent = `Newer files for ${ask.package}:`;
    document.getElementById('choice-options').replaceChildren(...ask.options.map(o => {
        const label = document.createElement('label');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.dataset.fileId = String(o.file_id);
        box.addEventListener('change', updateChoiceDownload);
        const text = document.createElement('span');
        text.textContent = o.version ? `${o.file_name} (version ${o.version})` : o.file_name;
        label.append(box, text);
        return label;
    }));
    updateChoiceDownload();
    choiceOverlay.classList.remove('hidden');
};
function checkedChoices() {
    return [...document.querySelectorAll('#choice-options input:checked')]
        .map(box => Number(box.dataset.fileId));
}
function updateChoiceDownload() {
    document.getElementById('btn-choice-download').disabled = checkedChoices().length === 0;
}
document.getElementById('btn-choice-download').addEventListener('click', () => {
    const ids = checkedChoices();
    if (ids.length) answerChoice(ids);
});
document.getElementById('btn-choice-skip').addEventListener('click', () => answerChoice([]));

// -- Replace File pop-up: an update is already in the folder. The queue is
// stopped until it is answered; Skip (or Escape) keeps the file. --
const replaceOverlay = document.getElementById('replace-overlay');
let replaceId = null;
function answerReplace(replace) {
    if (replaceId === null) return;
    const id = replaceId;
    replaceId = null;
    replaceOverlay.classList.add('hidden');
    api().answer_choice(id, replace);
}
window.onAskReplace = (ask) => {
    replaceId = ask.id;
    document.getElementById('replace-text').textContent = `${ask.file_name} already exists.`;
    replaceOverlay.classList.remove('hidden');
};
document.getElementById('btn-replace').addEventListener('click', () => answerReplace(true));
document.getElementById('btn-replace-skip').addEventListener('click', () => answerReplace(false));

document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (choiceId !== null) answerChoice([]);
    if (replaceId !== null) answerReplace(false);
});

// -- Context Menu --
let ctxMenu = null;
function hideContextMenu() { if (ctxMenu) { ctxMenu.remove(); ctxMenu = null; } }
document.addEventListener('click', hideContextMenu);

downloadList.addEventListener('contextmenu', (e) => {
    e.preventDefault();
    hideContextMenu();
    const item = e.target.closest('.dl-item');
    if (!item) return;
    const id = item.dataset.id;
    const status = item.querySelector('.status').classList[1];

    ctxMenu = document.createElement('div');
    ctxMenu.className = 'context-menu';
    ctxMenu.style.left = e.pageX + 'px';
    ctxMenu.style.top = e.pageY + 'px';

    const removeBtn = document.createElement('div');
    removeBtn.textContent = 'Remove';
    removeBtn.onclick = () => { api().remove(id); hideContextMenu(); };
    ctxMenu.appendChild(removeBtn);

    if (status === 'error' || status === 'cancelled' || status === 'paused') {
        const deleteBtn = document.createElement('div');
        deleteBtn.textContent = 'Delete';
        deleteBtn.onclick = () => { api().delete(id); hideContextMenu(); };
        ctxMenu.appendChild(deleteBtn);
    }

    const cancelQueuedBtn = document.createElement('div');
    cancelQueuedBtn.textContent = 'Cancel All Queued';
    cancelQueuedBtn.onclick = () => { cancelAllQueued(); hideContextMenu(); };
    ctxMenu.appendChild(cancelQueuedBtn);

    const clearBtn = document.createElement('div');
    clearBtn.textContent = 'Clear All Completed';
    clearBtn.onclick = () => { api().clear_completed(); hideContextMenu(); };
    ctxMenu.appendChild(clearBtn);

    document.body.appendChild(ctxMenu);
});

// Initial load once pywebview is ready
window.addEventListener('pywebviewready', () => {
    api().get_downloads().then(renderDownloads);
    api().get_tally().then(renderTally);
    api().is_first_run().then(first => { if (first) openSettings(); });
});

document.getElementById('btn-cancel-queued').addEventListener('click', cancelAllQueued);

// -- Settings --
document.getElementById('btn-settings').addEventListener('click', openSettings);
document.getElementById('btn-cancel').addEventListener('click', closeSettings);
document.getElementById('btn-save').addEventListener('click', saveSettings);
document.getElementById('btn-validate').addEventListener('click', validateKey);
document.getElementById('btn-browse').addEventListener('click', browseFolder);
document.getElementById('btn-browse-7z').addEventListener('click', browse7z);
document.getElementById('btn-register').addEventListener('click', async () => {
    try { await api().register(); document.getElementById('reg-status').textContent = '\u2713 Registered'; } catch(e) { document.getElementById('reg-status').textContent = '\u2717 ' + e; }
});
document.getElementById('btn-deregister').addEventListener('click', async () => {
    try { await api().deregister(); document.getElementById('reg-status').textContent = '\u2713 Removed'; } catch(e) { document.getElementById('reg-status').textContent = '\u2717 ' + e; }
});
document.getElementById('btn-register-modl').addEventListener('click', async () => {
    try { await api().register_modl(); document.getElementById('reg-modl-status').textContent = '\u2713 Registered'; } catch(e) { document.getElementById('reg-modl-status').textContent = '\u2717 ' + e; }
});
document.getElementById('btn-deregister-modl').addEventListener('click', async () => {
    try { await api().deregister_modl(); document.getElementById('reg-modl-status').textContent = '\u2713 Removed'; } catch(e) { document.getElementById('reg-modl-status').textContent = '\u2717 ' + e; }
});
document.getElementById('btn-getkey').addEventListener('click', () => api().open_api_key_page());

async function openSettings() {
    const cfg = await api().get_config();
    document.getElementById('cfg-apikey').value = cfg.api_key || '';
    document.getElementById('cfg-downloaddir').value = cfg.download_dir || '';
    document.getElementById('cfg-sevenzippath').value = cfg.seven_zip_path || '';
    document.getElementById('cfg-tray').checked = cfg.minimize_to_tray;
    document.getElementById('validate-status').textContent = '';

    const registered = await api().is_registered();
    document.getElementById('reg-status').textContent = registered ? '(currently registered)' : '(not registered)';

    const modlRegistered = await api().is_modl_registered();
    document.getElementById('reg-modl-status').textContent = modlRegistered ? '(currently registered)' : '(not registered)';

    settingsOverlay.classList.remove('hidden');
}

function closeSettings() {
    settingsOverlay.classList.add('hidden');
}

async function saveSettings() {
    const apiKey = document.getElementById('cfg-apikey').value;
    const downloadDir = document.getElementById('cfg-downloaddir').value;
    const sevenZipPath = document.getElementById('cfg-sevenzippath').value;
    const tray = document.getElementById('cfg-tray').checked;
    try {
        await api().save_config(apiKey, downloadDir, tray, sevenZipPath);
        closeSettings();
    } catch(e) {
        alert('Failed to save: ' + e);
    }
}

async function validateKey() {
    const key = document.getElementById('cfg-apikey').value;
    const status = document.getElementById('validate-status');
    if (!key) { status.textContent = 'Enter a key first.'; status.className = 'error'; return; }
    status.textContent = 'Validating...';
    status.className = '';
    try {
        const name = await api().validate_api_key(key);
        status.textContent = 'Connected as: ' + name;
        status.className = 'success';
    } catch(e) {
        status.textContent = 'Error: ' + e;
        status.className = 'error';
    }
}

async function browseFolder() {
    const current = document.getElementById('cfg-downloaddir').value;
    try {
        const path = await api().browse_folder(current);
        if (path) document.getElementById('cfg-downloaddir').value = path;
    } catch(e) {}
}

async function browse7z() {
    try {
        const path = await api().browse_7z();
        if (path) document.getElementById('cfg-sevenzippath').value = path;
    } catch(e) {}
}
