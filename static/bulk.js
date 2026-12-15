'use strict';

const byId = id => document.getElementById(id);
const tasks = Array.from(document.querySelectorAll('#bulk tbody tr'), row => ({
    row, name: row.querySelector('strong').textContent, size: Number(row.dataset.size),
    check: row.querySelector('input'), button: row.querySelector('.task'),
    bar: row.querySelector('progress'), amount: row.querySelector('.amount'),
    state: row.querySelector('.state'), status: 'Ready', bytes: 0
}));
const supported = window.isSecureContext && 'showDirectoryPicker' in window;
const selected = () => tasks.filter(task => task.check.checked);
let directory, database, running = 0;
const concurrency = 2;

function format(bytes) {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let i = 0;
    while (bytes >= 1024 && i < units.length - 1) {
        bytes /= 1024;
        i++;
    }
    return bytes.toFixed(i ? 1 : 0) + ' ' + units[i];
}

function update() {
    const list = selected();
    const total = list.reduce((sum, task) => sum + task.size, 0);
    const done = list.reduce((sum, task) => sum + task.bytes, 0);
    const complete = list.filter(task => task.status === 'Complete').length;
    byId('select-all').indeterminate = list.length > 0 && list.length < tasks.length;
    byId('select-all').checked = list.length === tasks.length;
    byId('folder').disabled = !supported || !list.length;
    byId('manifest').disabled = !list.length;
    byId('summary').textContent = directory
        ? complete + ' of ' + list.length + ' files complete · ' + format(done) + ' of ' + format(total)
        : list.length + ' of ' + tasks.length + ' files selected · ' + format(total);
    byId('overall').hidden = !directory;
    byId('overall').value = total ? done / total * 100 : complete === list.length ? 100 : 0;
    byId('pause').hidden = !list.some(t => ['Downloading', 'Queued'].includes(t.status));
    byId('resume').hidden = !list.some(t => ['Paused', 'Failed'].includes(t.status));
}

byId('select-all').onchange = event => {
    for (const task of tasks) task.check.checked = event.target.checked;
    update();
};
byId('manifest').onclick = () => {
    const lines = selected().map(t => new URL(t.row.dataset.url, location.href).href);
    const link = document.createElement('a');
    link.download = 'sierra-lane-' + byId('bulk').dataset.lane + '.txt';
    link.href = URL.createObjectURL(new Blob([lines.join('\n') + '\n'], {type: 'text/plain'}));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
};

// Store only local file handles and checkpoint metadata, never tickets or file data.
function openDatabase() {
    return new Promise((resolve, reject) => {
        const request = indexedDB.open('sierra-downloads', 1);
        request.onupgradeneeded = () => request.result.createObjectStore('files');
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
    });
}

function checkpoint(task, record) {
    return new Promise((resolve, reject) => {
        const tx = database.transaction('files', record ? 'readwrite' : 'readonly');
        const store = tx.objectStore('files');
        const key = task.row.dataset.version;
        const request = record ? store.put(record, key) : store.get(key);
        tx.oncomplete = () => resolve(request.result);
        tx.onabort = () => reject(tx.error);
    });
}

function progress(task) {
    const percent = task.size ? task.bytes / task.size * 100 : task.status === 'Complete' ? 100 : 0;
    task.bar.value = percent;
    task.amount.textContent = Math.floor(percent) + '% · ' + format(task.bytes);
}

function setState(task, status, message) {
    task.status = status;
    task.state.textContent = message || status;
    task.state.classList.toggle('failed', status === 'Failed');
    const action = {Queued:'Pause', Downloading:'Pause', Paused:'Resume', Failed:'Retry'}[status];
    task.button.hidden = !action;
    task.button.textContent = action || '';
    progress(task);
}

async function transfer(task, signal) {
    let handle;
    try {
        handle = await directory.getFileHandle(task.name);
        const file = await handle.getFile();
        const saved = await checkpoint(task);
        if (!saved || !await saved.handle.isSameEntry(handle) || saved.size !== file.size ||
            saved.modified !== file.lastModified || file.size > task.size) {
            throw new Error('File already exists. Choose another folder or move the file.');
        }
        task.bytes = file.size;
        if (file.size === task.size) return;
    } catch (error) {
        if (error.name !== 'NotFoundError') throw error;
        handle = null;
        task.bytes = 0;
    }
    const offset = task.bytes;
    const headers = offset ? {Range: 'bytes=' + offset + '-'} : {};
    const response = await fetch(task.row.dataset.url, {signal, headers, redirect:'error', credentials:'omit'});
    if (response.status === 403) throw new Error('Access expired or revoked. Refresh the review.');
    if (response.status === 409) throw new Error('Source changed. Refresh the review.');
    const range = 'bytes ' + offset + '-' + (task.size - 1) + '/' + task.size;
    if (response.status !== (offset ? 206 : 200) ||
        (offset && response.headers.get('Content-Range') !== range) ||
        response.headers.get('ETag') !== '"' + task.row.dataset.version + '"') {
        throw new Error('Unexpected download response (' + response.status + ').');
    }
    signal.throwIfAborted();
    if (!handle) {
        handle = await directory.getFileHandle(task.name, {create:true});
        const empty = await handle.getFile();
        if (empty.size) throw new Error('Destination file already exists.');
        // A tab crash discards uncommitted writes. Recognise our empty placeholder on return.
        await checkpoint(task, {handle, size:0, modified:empty.lastModified});
    }
    const output = await handle.createWritable({keepExistingData:offset > 0, mode:'exclusive'});
    try {
        if (offset) await output.seek(offset);
        const reader = response.body.getReader();
        while (true) {
            signal.throwIfAborted();
            const {value, done} = await reader.read();
            if (done) break;
            if (task.bytes + value.length > task.size) throw new Error('Unexpected file size.');
            await output.write(value);
            task.bytes += value.length;
        }
        if (task.bytes !== task.size) throw new Error('Incomplete transfer.');
    } finally {
        // Chromium commits a writable file on close. Preserve the written prefix even
        // when fetch was aborted or the connection dropped.
        await output.close();
        const file = await handle.getFile();
        if (file.size !== task.bytes) throw new Error('Could not verify saved size.');
        await checkpoint(task, {handle, size:file.size, modified:file.lastModified});
    }
}

async function start(task) {
    running++;
    task.controller = new AbortController();
    setState(task, 'Downloading');
    try {
        await transfer(task, task.controller.signal);
        setState(task, 'Complete');
    } catch (error) {
        if (task.controller.signal.aborted && error.name === 'AbortError') setState(task, 'Paused');
        else setState(task, 'Failed', error.message);
    } finally {
        task.controller.abort();
        task.controller = null;
        running--;
        pump();
    }
}

function pump() {
    for (const task of tasks) {
        if (running >= concurrency) break;
        if (task.status === 'Queued') start(task);
    }
    update();
}

function pause(task) {
    if (task.status === 'Queued') setState(task, 'Paused');
    if (task.status === 'Downloading') {
        setState(task, 'Pausing');
        task.controller.abort();
    }
}

function resume(task) {
    if (['Failed', 'Paused'].includes(task.status)) setState(task, 'Queued');
}

for (const task of tasks) {
    task.check.onchange = update;
    task.button.onclick = () => {
        if (['Paused', 'Failed'].includes(task.status)) resume(task);
        else pause(task);
        pump();
    };
}
byId('pause').onclick = () => { tasks.forEach(pause); update(); };
byId('resume').onclick = () => { tasks.forEach(resume); pump(); };
byId('folder').onclick = async () => {
    try {
        const destination = await window.showDirectoryPicker({mode:'readwrite'});
        database = await openDatabase();
        directory = destination;
    } catch (error) {
        if (error.name !== 'AbortError') byId('notice').textContent = error.message;
        return;
    }
    byId('notice').textContent = 'Destination: ' + directory.name;
    byId('folder').hidden = true;
    byId('select-all').disabled = true;
    for (const task of tasks) {
        task.check.disabled = true;
        setState(task, task.check.checked ? 'Queued' : 'Excluded');
    }
    pump();
};
window.addEventListener('beforeunload', event => {
    if (running) {
        event.preventDefault();
        event.returnValue = true;
    }
});
setInterval(() => {
    if (!running) return;
    for (const task of tasks) if (task.controller) progress(task);
    update();
}, 350);
if (!supported) byId('notice').textContent = 'Folder access is unavailable here. You can download the manifest instead.';
update();
