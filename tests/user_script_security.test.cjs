const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..');
const SCRIPT = path.join(ROOT, 'user_script', 'embyToLocalPlayer.user.js');
const SOURCE = fs.readFileSync(SCRIPT, 'utf8');

function extract(startMarker, endMarker) {
    const start = SOURCE.indexOf(startMarker);
    const end = SOURCE.indexOf(endMarker, start + startMarker.length);
    assert.notEqual(start, -1, `missing start marker: ${startMarker}`);
    assert.notEqual(end, -1, `missing end marker: ${endMarker}`);
    return SOURCE.slice(start, end);
}

function loadLogger() {
    const calls = [];
    const snippet = extract('    const originFetch = fetch;', '    function myBool');
    const sandbox = {
        URL,
        URLSearchParams,
        WeakSet,
        console: { log: (...args) => calls.push(args) },
        fetch: () => Promise.resolve(),
    };
    const logger = vm.runInNewContext(`(() => {
        const config = { logLevel: 3 };
        ${snippet}
        return logger;
    })()`, sandbox);
    return { logger, calls };
}

function stringifyCalls(calls) {
    return JSON.stringify(calls, (_key, value) => {
        if (typeof value === 'bigint') return String(value);
        return value;
    });
}

class FakeText {
    constructor(text) {
        this.nodeType = 3;
        this.nodeValue = String(text);
        this.parentNode = null;
    }

    get textContent() {
        return this.nodeValue;
    }

    set textContent(value) {
        this.nodeValue = String(value ?? '');
    }
}

class FakeElement {
    constructor(tagName) {
        this.tagName = String(tagName).toUpperCase();
        this.children = [];
        this.parentNode = null;
        this.style = { cssText: '', animation: '' };
        this.id = '';
        this.className = '';
        this._text = undefined;
        this.innerHTML = '';
        this.listeners = {};
    }

    appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
    }

    insertBefore(child, reference) {
        child.parentNode = this;
        const index = this.children.indexOf(reference);
        if (index < 0) this.children.push(child);
        else this.children.splice(index, 0, child);
        return child;
    }

    addEventListener(type, callback) {
        this.listeners[type] = this.listeners[type] || [];
        this.listeners[type].push(callback);
    }

    remove() {
        if (!this.parentNode) return;
        this.parentNode.children = this.parentNode.children.filter(child => child !== this);
        this.parentNode = null;
    }

    get textContent() {
        if (this._text !== undefined) return this._text;
        return this.children.map(child => child.textContent).join('');
    }

    set textContent(value) {
        this._text = undefined;
        this.children = [];
        const text = String(value ?? '');
        if (text) this.appendChild(new FakeText(text));
    }
}

function descendants(node) {
    return (node.children || []).flatMap(child => [child, ...descendants(child)]);
}

function loadPlayNotify(document) {
    const snippet = extract('    function playNotifiy(', '    let menuRegistry');
    return vm.runInNewContext(`(() => {
        ${snippet}
        return playNotifiy;
    })()`, { document, setTimeout: () => 1 });
}

function loadAddOpenFolderElement(deps) {
    const snippet = extract('    async function _addOpenFolderElement', '    async function addFileNameElement');
    return vm.runInNewContext(`(() => {
        const { config, sleep, getVisibleElement, allItemDataCache, logger, sendDataToLocalServer, document } = deps;
        ${snippet}
        return _addOpenFolderElement;
    })()`, { deps });
}

function loadSendDataToLocalServer(deps) {
    const snippet = extract('    function sendDataToLocalServer', '    let serverName');
    return vm.runInNewContext(`(() => {
        const { GM_xmlhttpRequest, logger, alert } = deps;
        ${snippet}
        return sendDataToLocalServer;
    })()`, { deps });
}

function loadCreateFileNameElement(document) {
    const snippet = extract('    function createFileNameElement', '    async function _addOpenFolderElement');
    return vm.runInNewContext(`(() => {
        ${snippet}
        return createFileNameElement;
    })()`, { document });
}

test('logger snapshots and redacts nested credentials without exposing original objects', () => {
    const { logger, calls } = loadLogger();
    const payload = {
        title: 'A normal title',
        API_KEY: 'SECRET_API_KEY',
        accessToken: 'SECRET_ACCESS_TOKEN',
        access_token: 'SECRET_ACCESS_TOKEN_2',
        Authorization: 'Bearer SECRET_AUTH',
        Cookie: 'session=SECRET_COOKIE',
        'X-Emby-Token': 'SECRET_EMBY',
        'x-plex-token': 'SECRET_PLEX',
        '%61ccess%5Ftoken': 'SECRET_ENCODED_KEY',
        sessionId: 'SECRET_SESSION',
        nested: [{ stage: 'playing', password: 'SECRET_NESTED_PASSWORD' }],
    };
    payload.circular = payload;
    const original = JSON.stringify({ ...payload, circular: '[self]' });
    const error = new Error('request failed https://user:SECRET_ERROR_PASS@example.test/item?token=SECRET_ERROR_TOKEN');
    error.stack = 'Error: failed Authorization: Bearer SECRET_STACK_TOKEN';
    const url = new URL('https://user:SECRET_URL_PASS@example.test/item?api_key=SECRET_URL_KEY&next=https%3A%2F%2Fnested.test%2F%3Ftoken%3DSECRET_NESTED_URL');
    const header = 'Authorization: Bearer SECRET_HEADER; X-Plex-Token=SECRET_HEADER_PLEX';

    assert.doesNotThrow(() => logger.info('Playing', payload, error, url, header));
    const output = stringifyCalls(calls);
    for (const secret of [
        'SECRET_API_KEY',
        'SECRET_ACCESS_TOKEN',
        'SECRET_ACCESS_TOKEN_2',
        'SECRET_AUTH',
        'SECRET_COOKIE',
        'SECRET_EMBY',
        'SECRET_PLEX',
        'SECRET_ENCODED_KEY',
        'SECRET_SESSION',
        'SECRET_NESTED_PASSWORD',
        'SECRET_ERROR_PASS',
        'SECRET_ERROR_TOKEN',
        'SECRET_STACK_TOKEN',
        'SECRET_URL_PASS',
        'SECRET_URL_KEY',
        'SECRET_NESTED_URL',
        'SECRET_HEADER',
        'SECRET_HEADER_PLEX',
    ]) {
        assert.equal(output.includes(secret), false, `secret leaked: ${secret}`);
    }
    assert.equal(output.includes('A normal title'), true);
    assert.equal(output.includes('playing'), true);
    assert.notStrictEqual(calls[0][2], payload);
    assert.notStrictEqual(calls[0][2].nested, payload.nested);
    assert.equal(JSON.stringify({ ...payload, circular: '[self]' }), original);
});

test('logger handles cycles, deep values, throwing getters, and proxies without throwing', () => {
    const { logger, calls } = loadLogger();
    const cycle = { name: 'cycle' };
    cycle.self = cycle;
    let deep = {};
    const deepRoot = deep;
    for (let index = 0; index < 20; index += 1) {
        deep.next = {};
        deep = deep.next;
    }
    const getter = {};
    Object.defineProperty(getter, 'boom', {
        enumerable: true,
        get() {
            throw new Error('getter should be omitted');
        },
    });
    const proxy = new Proxy({}, { ownKeys() { throw new Error('proxy should be omitted'); } });

    assert.doesNotThrow(() => logger.debug(cycle, deepRoot, getter, proxy));
    const output = stringifyCalls(calls);
    assert.equal(output.includes('[Circular]'), true);
    assert.equal(output.includes('[MaxDepth]'), true);
    assert.equal(output.includes('getter should be omitted'), false);
});

test('sendDataToLocalServer reports only validated busy and mpv configuration errors', () => {
    let request;
    const alerts = [];
    const logs = [];
    const sendDataToLocalServer = loadSendDataToLocalServer({
        GM_xmlhttpRequest: options => { request = options; },
        logger: { info: (...args) => logs.push(args), error: () => {} },
        alert: message => alerts.push(message),
    });

    sendDataToLocalServer({ title: 'movie' }, 'embyToLocalPlayer');
    assert.equal(typeof request.onload, 'function');

    request.onload({
        status: 409,
        responseText: JSON.stringify({ error: 'playback_busy', token: 'SECRET_RESPONSE_TOKEN' }),
    });
    assert.deepEqual(alerts, ['已有播放正在进行中，请先关闭当前播放器后再播放']);
    assert.equal(JSON.stringify(logs).includes('SECRET_RESPONSE_TOKEN'), false);

    request.onload({ status: 409, responseText: JSON.stringify({ error: 'other' }) });
    request.onload({ status: 500, responseText: JSON.stringify({ error: 'playback_busy' }) });
    request.onload({ status: 409, responseText: 'not-json' });
    request.onload({ status: 422, responseText: JSON.stringify({ error: 'playback_busy' }) });
    assert.deepEqual(alerts, ['已有播放正在进行中，请先关闭当前播放器后再播放']);
    request.onload({ status: 422, responseText: JSON.stringify({ error: 'mpv_not_configured' }) });
    assert.equal(alerts.length, 2);
    assert.match(alerts[1], /mpv\.net.*\[exe\]/);
});

test('play notification keeps static markup and inserts dynamic values as text', () => {
    const body = new FakeElement('body');
    const head = new FakeElement('head');
    const document = {
        body,
        head,
        createElement: tagName => new FakeElement(tagName),
        createTextNode: value => new FakeText(value),
        getElementById: id => [...descendants(head), ...descendants(body)].find(node => node.id === id) || null,
    };
    const playNotifiy = loadPlayNotify(document);
    const title = '<img src=x onerror="globalThis.__unsafe=1">';
    const subtitle = 'Episode & <svg onload="globalThis.__unsafe=1">';
    playNotifiy(title, subtitle);

    const notification = body.children.at(-1);
    assert.ok(notification);
    assert.match(notification.innerHTML, /<svg/);
    assert.equal(notification.innerHTML.includes(title), false);
    assert.equal(notification.textContent, title + subtitle);
    assert.equal(descendants(notification).some(node => node.tagName === 'IMG' || node.tagName === 'SVG' && node !== notification), false);
    const dynamicNodes = descendants(notification).filter(node => node.tagName === 'DIV');
    assert.equal(dynamicNodes.some(node => node.textContent === title), true);
    assert.equal(dynamicNodes.some(node => node.textContent === subtitle), true);
});

test('strm path appends a break and text node while retaining existing nodes and events', async () => {
    const document = {
        createElement: tagName => new FakeElement(tagName),
        createTextNode: value => new FakeText(value),
        querySelectorAll: () => [],
    };
    const mediaSources = new FakeElement('div');
    const pathDiv = new FakeElement('div');
    pathDiv.className = 'sectionTitle sectionTitle-cards';
    const existing = new FakeElement('span');
    existing.textContent = 'https://server.example/movie.strm';
    const existingListener = () => {};
    existing.addEventListener('click', existingListener);
    pathDiv.appendChild(existing);
    const button = new FakeElement('a');
    pathDiv.insertAdjacentHTML = () => {};
    mediaSources.querySelector = selector => {
        if (selector.startsWith('div[class^=')) return pathDiv;
        if (selector === 'a#openFolderButton') return button;
        return null;
    };
    document.querySelectorAll = () => [mediaSources];
    const sent = [];
    const addOpenFolderElement = loadAddOpenFolderElement({
        config: { disableOpenFolder: false },
        sleep: async () => {},
        getVisibleElement: elements => elements[0],
        allItemDataCache: { item1: { Path: 'https://cdn.example/movie.strm?token=SECRET_PATH_TOKEN' } },
        logger: { info: () => {} },
        sendDataToLocalServer: (data, route) => sent.push({ data, route }),
        document,
    });

    await addOpenFolderElement('item1');
    assert.strictEqual(pathDiv.children[0], existing);
    assert.deepEqual(existing.listeners.click, [existingListener]);
    assert.equal(pathDiv.children[1].tagName, 'BR');
    assert.equal(pathDiv.children[2].nodeValue, 'https://cdn.example/movie.strm?token=SECRET_PATH_TOKEN');
    assert.equal(button.listeners.click.length, 1);
    button.listeners.click[0]();
    assert.equal(sent.length, 1);
    assert.equal(sent[0].route, 'openFolder');
    assert.equal(sent[0].data.full_path, 'https://cdn.example/movie.strm?token=SECRET_PATH_TOKEN');
});

test('file name metadata is inserted as text nodes', () => {
    const document = {
        createElement: tagName => new FakeElement(tagName),
        createTextNode: value => new FakeText(value),
    };
    const createFileNameElement = loadCreateFileNameElement(document);
    const element = createFileNameElement(
        '<img src=x onerror="globalThis.__unsafe=4">',
        '<svg onload="globalThis.__unsafe=5">/media/movie.strm',
        true,
    );
    assert.equal(element.id, 'addFileNameElement');
    assert.equal(element.children[0].nodeType, 3);
    assert.equal(element.children[0].nodeValue.startsWith('<img'), true);
    assert.equal(element.children[1].tagName, 'BR');
    assert.equal(element.children[2].nodeType, 3);
    assert.equal(element.children[2].nodeValue.startsWith('<svg'), true);
});

function loadPlaybackInfo({
    server = 'emby', currentUserId = 'current-test-user', savedUserId = 'saved-test-user',
    hasUserGetter = true, webPlayer = false, itemType = 'Movie',
    failProbe = false, pendingMetadataChange = false,
} = {}) {
    const lookup = extract('    async function apiClientGetWithCache', '    async function deailWithItemInfo');
    const interception = extract('    unsafeWindow.fetch = async', '    setModeSwitchMenu(etlpStorageKeys.webPlayerEnable');
    const effects = [];
    const requests = [];
    const calls = [];
    const { logger, calls: logs } = loadLogger();
    const unsafeWindow = {};
    const ApiClient = {
        _serverInfo: { UserId: savedUserId },
        _deviceName: 'embyToLocalPlayer',
        getItem: async () => ({ Type: itemType }),
        async getPlaybackInfo(...args) {
            calls.push(args);
            const [itemId, options, profile] = args;
            // Match the bundled Emby API: options lead the query; the profile is in the body.
            const query = new URLSearchParams(options);
            query.append('reqformat', 'json');
            const url = 'https://example.test/emby/Items/' + itemId + '/PlaybackInfo?' + query;
            const response = await unsafeWindow.fetch(url, {
                method: 'POST', headers: { 'Content-Type': 'text/plain' },
                body: JSON.stringify({ DeviceProfile: profile }),
            });
            if (!response.ok) throw new Error('PlaybackInfo failed: ' + url);
            return response.json();
        },
    };
    if (hasUserGetter) ApiClient.getCurrentUserId = () => currentUserId;
    const originFetch = async (input, options) => {
        const url = new URL(typeof input === 'string' ? input : input.url);
        const mode = url.searchParams.get('IsPlayback');
        const embyProbe = server === 'emby' && mode !== 'true' && !url.searchParams.has('StartTimeTicks');
        // In Emby 4.11.0.21 the bare probe defaults to playback and returns 500 for these files.
        const status = embyProbe && (mode !== 'false' || failProbe) ? 500 : 200;
        requests.push({ url, options, status });
        return new Response(JSON.stringify({
            MediaSources: [{ Path: '/movies/test.strm', RunTimeTicks: 20 }],
            PlaySessionId: 'test-session',
        }), { status });
    };

    const probe = vm.runInNewContext(`(() => {
        let serverName = server;
        let metadataMayChange = pendingMetadataChange, episodesInfoCache = [], playlistInfoCache = null;
        const resumePlaybackCache = {}, allPlaybackCache = {}, resumeItemDataCache = {}, allItemDataCache = {};
        const localStorage = { getItem: () => (webPlayer ? 'true' : null) };
        const etlpStorageKeys = { webPlayerEnable: 'webPlayerEnable' };
        const episodesInfoRe = /(?!)/, metadataChangeRe = /(?!)/, itemInfoRe = /\\/Items\\/(\\w+)\\?/;
        const config = { disableForLiveTv: true }, GM_info = {}, navigator = { userAgent: 'test' };
        const console = { time() {}, timeEnd() {} };
        const makeItemIdCorrect = id => id;
        const playNotifiy = () => effects.push('notice');
        const embyToLocalPlayer = () => effects.push('external playback');
        const addFileNameElement = () => effects.push('DOM file name');
        const addOpenFolderElement = () => effects.push('DOM open folder');
        const cloneAndCacheFetch = () => effects.push('interceptor cache');
        const cleanOptionalCache = () => effects.push('invalidate cache');
        const removeErrorWindowsMultiTimes = () => effects.push('error fallback');
        ${lookup}
        ${interception}
        return itemId => getPlaybackWithCace(itemId, true);
    })()`, { server, pendingMetadataChange, webPlayer, ApiClient, unsafeWindow, originFetch, effects, logger });

    const native = (isPlayback, includeStartTime = true) => {
        const url = new URL('https://example.test/emby/Items/42/PlaybackInfo?UserId=native-test-user');
        if (isPlayback !== undefined) url.searchParams.set('IsPlayback', String(isPlayback));
        if (isPlayback !== undefined && includeStartTime) url.searchParams.set('StartTimeTicks', '0');
        return unsafeWindow.fetch(new Request(url, { method: 'POST' }));
    };
    return { probe, getPlaybackInfo: ApiClient.getPlaybackInfo, native, effects, requests, calls, logs };
}

test('large explicit queues retain order and selected source within the local HTTP body limit', async () => {
    const snippet = extract('    async function embyToLocalPlayer(', '    async function apiClientGetWithCache(');
    const posted = [];
    const client = { _appName: 'Emby Web', _serverAddress: 'http://example.test', _serverVersion: '4.11',
        _userAuthInfo: { AccessToken: 'SKIP_PRIVATE_STATE' } };
    const send = vm.runInNewContext(snippet + '\nembyToLocalPlayer', {
        ApiClient: client, localStorage: { getItem: () => 'true' }, etlpStorageKeys: {},
        removeErrorWindowsMultiTimes: () => {}, TextEncoder,
        sendDataToLocalServer: data => posted.push(data),
    });
    const rows = Array.from({ length: 1000 }, (_, n) => ({
        Id: String(n + 1), Overview: '剧集简介'.repeat(150),
        MediaSources: [{ Id: 'source-' + (n + 1), Path: '/library/show.mkv' }],
    }));
    const playback = { MediaSources: rows[679].MediaSources };
    const extra = { playlistInfo: rows, episodesInfo: rows, mainEpInfo: rows[679] };
    await send('/emby/Items/680/PlaybackInfo', {}, playback, extra);
    assert.equal(posted.length, 1);
    const body = JSON.stringify(posted[0]);
    assert.ok(Buffer.byteLength(body) <= 1024 * 1024);
    assert.equal(body.includes('SKIP_PRIVATE_STATE'), false);
    assert.deepEqual(Array.from(posted[0].extraData.playlistInfo, row => row.Id), rows.map(row => row.Id));
    assert.equal(posted[0].extraData.mainEpInfo.Id, '680');
    assert.equal(posted[0].extraData.episodesInfo[0].MediaSources[0].Id, 'source-680');
    assert.equal(extra.episodesInfo.length, 1000);
    assert.ok(rows[679].Overview);
});

test('item and season lookups request chapters and alternate media sources', async () => {
    const source = extract('    async function apiClientGetWithCache', '    async function getPlaybackWithCace');
    const seen = [];
    const ApiClient = {
        _serverInfo: { UserId: 'user' },
        getItem: (user, id, options) => seen.push([user, id, options]),
        getEpisodes: (id, options) => seen.push([id, options.SeasonId, options]),
    };
    const lookup = vm.runInNewContext(source + '\napiClientGetWithCache', { ApiClient, logger: loadLogger().logger });
    await lookup('item', [], 'getItem');
    await lookup('season', [], 'getEpisodes');
    assert.deepEqual(seen.map(row => row.slice(0, 2)), [['user', 'item'], ['season', 'season']]);
    for (const [, , options] of seen) {
        assert.deepEqual(options.Fields.split(','), ['MediaSources', 'Path', 'AlternateMediaSources', 'Chapters']);
    }
});

test('Emby media-source lookup sends the current user and explicit metadata mode, without interception effects', async () => {
    const oldShape = loadPlaybackInfo();
    await assert.rejects(oldShape.getPlaybackInfo('42', { UserId: 'current-test-user' }), /PlaybackInfo failed/);
    assert.equal(oldShape.requests[0].status, 500);
    for (const scenario of [
        { options: { pendingMetadataChange: true }, expected: 'current-test-user' },
        { options: { hasUserGetter: false }, expected: 'saved-test-user' },
        { options: { currentUserId: '' }, expected: 'saved-test-user' },
    ]) {
        const { probe, effects, requests, calls, logs } = loadPlaybackInfo(scenario.options);
        const result = await probe('42');
        assert.equal(result.MediaSources[0].Path, '/movies/test.strm');
        assert.equal(result.PlaySessionId, 'test-session');
        assert.equal(calls.length, 1);
        assert.deepEqual(Object.keys(calls[0][1]), ['UserId', 'IsPlayback']);
        assert.equal(calls[0].length, 2);
        assert.equal(requests.length, 1);
        assert.equal(requests[0].status, 200);
        assert.equal(requests[0].url.searchParams.get('UserId'), scenario.expected);
        assert.equal(requests[0].url.searchParams.get('IsPlayback'), 'false');
        assert.equal(requests[0].url.searchParams.has('StartTimeTicks'), false);
        assert.equal(requests[0].options.body, '{}');
        assert.deepEqual(effects, scenario.options.pendingMetadataChange ? ['invalidate cache'] : []);
        assert.equal(stringifyCalls(logs).includes(scenario.expected), false);
    }
});

test('unknown Emby user keeps the original PlaybackInfo call shape', async () => {
    const { probe, requests, calls, effects } = loadPlaybackInfo({ currentUserId: null, savedUserId: null });
    await assert.rejects(probe('42'), /PlaybackInfo failed/);
    assert.deepEqual(calls, [['42']]);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url.searchParams.has('UserId'), false);
    assert.deepEqual(effects, []);
});

test('other web clients retain native playback without ETLP cache, overlay or XHR hooks', async () => {
    for (const server of ['jellyfin', 'plex', 'unknown']) {
        const client = loadPlaybackInfo({ server });
        assert.equal((await client.native(true)).status, 200);
        assert.equal(client.requests.length, 1);
        assert.deepEqual(client.calls, []);
        assert.deepEqual(client.effects, []);
    }
    assert.doesNotMatch(SOURCE, /showTaskManager|etlpTaskManager|showGuiMenu/);
    assert.doesNotMatch(SOURCE, /XMLHttpRequest\.prototype|plexToLocalPlayer|@match\s+https:\/\/app\.plex\.tv/);
});

test('native playback triggers ETLP once; native peek and browser playback stay on Emby Web', async () => {
    const external = loadPlaybackInfo();
    assert.equal(await external.native(true, false), undefined);
    assert.deepEqual(external.effects, ['notice', 'external playback']);
    assert.equal(external.requests.length, 1);
    assert.equal(external.requests[0].url.searchParams.get('UserId'), 'current-test-user');

    for (const [enabled, isPlayback] of [[false, false], [true, true]]) {
        const browser = loadPlaybackInfo({ webPlayer: enabled });
        assert.equal((await browser.native(isPlayback)).status, 200);
        assert.equal(browser.requests.length, 1);
        assert.equal(browser.requests[0].url.searchParams.get('IsPlayback'), String(isPlayback));
        assert.equal(browser.requests[0].url.searchParams.get('StartTimeTicks'), '0');
        assert.deepEqual(browser.calls, []);
        assert.deepEqual(browser.effects, ['DOM file name', 'DOM open folder', 'interceptor cache']);
    }
});

test('live TV still falls through to native playback and failed probes preserve existing error handling', async () => {
    const liveTv = loadPlaybackInfo({ itemType: 'TvChannel' });
    assert.equal((await liveTv.native(true)).status, 200);
    assert.equal(liveTv.requests.length, 2);
    assert.equal(liveTv.requests[1].url.searchParams.get('IsPlayback'), 'true');
    assert.deepEqual(liveTv.effects, []);

    const failure = loadPlaybackInfo({ failProbe: true });
    assert.equal(await failure.native(true), undefined);
    assert.equal(failure.requests.length, 1);
    assert.deepEqual(failure.effects, ['error fallback']);
    const output = stringifyCalls(failure.logs);
    assert.match(output, /PlaybackInfo failed/);
    assert.doesNotMatch(output, /current-test-user|native-test-user/);
});
