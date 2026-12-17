// Sandboxed reports have an opaque origin. Give each page private, temporary
// storage so libraries checking preferences can initialise without cookies.
(() => {
    // Cookie probes should behave like a browser with cookies disabled.
    Object.defineProperty(document, 'cookie', {get: () => '', set: () => {}});
    function storage() {
        const data = Object.create(null);
        const api = {
            get length() { return Object.keys(data).length; },
            key(index) { return Object.keys(data)[index] ?? null; },
            getItem(key) { return data[key] ?? null; },
            setItem(key, value) { data[key] = String(value); },
            removeItem(key) { delete data[key]; },
            clear() { for (const key of Object.keys(data)) delete data[key]; }
        };
        // Support both getItem("key") and storage.keyName access.
        return new Proxy(data, {
            get(target, key) { return key in api ? api[key] : target[key]; },
            set(target, key, value) { api.setItem(key, value); return true; }
        });
    }
    for (const name of ['localStorage', 'sessionStorage']) {
        Object.defineProperty(window, name, {value: storage(), configurable: true});
    }
})();
