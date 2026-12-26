// 真实浏览器端到端测试：无第三方依赖，Node 24 内置 WebSocket + Edge DevTools Protocol（CDP）
// 场景：电脑页面（本机 127.0.0.1）+ iPhone 模拟页面（经局域网 IP 访问）
//  1. 设备自动发现、默认身份（Windows 电脑 / iPhone）、布局与零外部请求
//  2. iPhone 选择“电脑收件箱”，上传照片 + 小文本 + 160MB 大文件（分片并发），验证进度/完成态/落盘哈希/电脑端实时收件
//  3. 电脑选择 iPhone，发送文档 + 30MB 文件，iPhone 实时收件、保存（真实浏览器下载）并校验哈希、预览链接
//  4. iPhone 选择电脑页面设备，发送文字（含 HTML 字面量测试 XSS 转义）与图片，验证定向推送
//  5. 二维码弹窗渲染截图（随后由 Python + OpenCV 解码验证）
//  6. 口令模式：错误口令重试、正确口令进入、二维码/下载链接携带口令；?pin= 魔法链接自动登录
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import net from 'node:net';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PROJECT = path.resolve(HERE, '..');
const ROOT = path.resolve(PROJECT, '..');
const TMP = path.join(ROOT, 'data', 'tmp');
const E2E_DIR = path.join(TMP, 'e2e-artifacts');
const SHOTS = path.join(PROJECT, 'screenshots');
const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1';
const MANIFEST = JSON.parse(fs.readFileSync(path.join(TMP, 'e2e_files', 'manifest.json'), 'utf8'));
const F = Object.fromEntries(MANIFEST.map((x) => [x.key, x]));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const artifacts = { startedAt: new Date().toISOString() };

function log(msg) { console.log(msg); }
function check(cond, msg, extra) {
  if (!cond) throw new Error('断言失败：' + msg + (extra !== undefined ? ' => ' + JSON.stringify(extra) : ''));
}
function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.once('error', reject);
    s.listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => resolve(p)); });
  });
}
async function waitForFn(fn, timeout, interval, label) {
  const end = Date.now() + timeout;
  let lastErr = null;
  while (Date.now() < end) {
    try { const v = await fn(); if (v) return v; } catch (e) { lastErr = e; }
    await sleep(interval);
  }
  throw new Error('等待超时：' + label + (lastErr ? ' | 最后错误：' + lastErr.message : ''));
}
function sha256File(p) {
  const h = crypto.createHash('sha256');
  const fd = fs.openSync(p, 'r');
  const buf = Buffer.alloc(4 * 1024 * 1024);
  let n;
  try { while ((n = fs.readSync(fd, buf, 0, buf.length, null)) > 0) h.update(buf.subarray(0, n)); }
  finally { fs.closeSync(fd); }
  return h.digest('hex');
}
function walkFiles(dir, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) { if (!e.name.startsWith('.')) walkFiles(p, out); }
    else if (!e.name.startsWith('.')) out.push(p);
  }
  return out;
}
function stopTree(proc) {
  if (!proc || proc.exitCode !== null) return;
  try { spawnSync('taskkill', ['/pid', String(proc.pid), '/T', '/F'], { stdio: 'ignore' }); } catch (e) {}
}

/* ---------------- 服务端进程 ---------------- */
function startServer(port, inbox, extra = []) {
  fs.rmSync(inbox, { recursive: true, force: true });
  fs.mkdirSync(inbox, { recursive: true });
  // 设置环境变量 JIUFast_EXE 可让整套浏览器测试直接跑在打包后的「啾快传.exe」上
  const exePath = process.env.JIUFast_EXE || '';
  const cmd = exePath || 'python';
  const args = exePath
    ? ['--port', String(port), '--dir', inbox, '--no-open', ...extra]
    : ['-u', path.join(PROJECT, 'jiufast.py'), '--port', String(port), '--dir', inbox, ...extra];
  const proc = spawn(cmd, args, {
    cwd: PROJECT, env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true
  });
  const srv = { proc, lines: [], port, inbox };
  const onData = (buf) => {
    const text = buf.toString('utf8');
    srv.lines.push(text);
    for (const line of text.split(/\r?\n/)) if (line.trim()) log('  [srv] ' + line);
  };
  proc.stdout.on('data', onData);
  proc.stderr.on('data', onData);
  return srv;
}
async function waitServer(srv) {
  await waitForFn(async () => {
    if (srv.proc.exitCode !== null) throw new Error('服务端提前退出');
    try { const r = await fetch(`http://127.0.0.1:${srv.port}/api/info`); return r.ok; } catch (e) { return false; }
  }, 15000, 150, '服务端启动');
  const r = await fetch(`http://127.0.0.1:${srv.port}/api/info`);
  return r.json();
}

/* ---------------- CDP 客户端 ---------------- */
class CDP {
  constructor(wsUrl, label) {
    this.wsUrl = wsUrl; this.label = label; this.seq = 0; this.pending = new Map(); this.listeners = new Map(); this.errors = []; this.closed = false;
  }
  connect() {
    return new Promise((resolve, reject) => {
      let settled = false;
      this.ws = new WebSocket(this.wsUrl);
      this.ws.addEventListener('open', () => { if (!settled) { settled = true; resolve(); } });
      this.ws.addEventListener('error', () => { if (!settled) { settled = true; reject(new Error(this.label + ': WebSocket 连接失败')); } });
      this.ws.addEventListener('close', () => {
        this.closed = true;
        for (const p of this.pending.values()) { clearTimeout(p.timer); p.reject(new Error(this.label + ': CDP 连接已关闭')); }
        this.pending.clear();
      });
      this.ws.addEventListener('message', (ev) => {
        let msg; try { msg = JSON.parse(typeof ev.data === 'string' ? ev.data : Buffer.from(ev.data).toString('utf8')); } catch (e) { return; }
        if (msg.id !== undefined) {
          const p = this.pending.get(msg.id); if (!p) return;
          this.pending.delete(msg.id); clearTimeout(p.timer);
          if (msg.error) p.reject(new Error(this.label + ' CDP 错误：' + msg.error.message)); else p.resolve(msg.result);
        } else this.handleEvent(msg);
      });
    });
  }
  handleEvent(msg) {
    if (msg.method === 'Runtime.exceptionThrown') {
      const d = msg.params.exceptionDetails;
      this.errors.push('EXCEPTION: ' + (d.exception && d.exception.description ? d.exception.description : d.text));
    } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
      this.errors.push('CONSOLE.ERROR: ' + msg.params.args.map((a) => a.value !== undefined ? a.value : (a.description || '')).join(' '));
    } else if (msg.method === 'Log.entryAdded' && msg.params.entry.level === 'error') {
      const e = msg.params.entry;
      this.errors.push('LOG.ERROR: ' + e.text + ' [' + (e.url || '') + ']');
    }
    const fns = this.listeners.get(msg.method);
    if (fns) for (const fn of fns) { try { fn(msg.params); } catch (e) {} }
  }
  send(method, params = {}, timeoutMs = 30000) {
    if (this.closed) return Promise.reject(new Error(this.label + ': CDP 连接已关闭'));
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(this.label + ' CDP 超时：' + method)); }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  on(method, fn) { if (!this.listeners.has(method)) this.listeners.set(method, []); this.listeners.get(method).push(fn); }
}
async function launchEdge(debugPort, profileDir) {
  fs.rmSync(profileDir, { recursive: true, force: true });
  fs.mkdirSync(profileDir, { recursive: true });
  const stderrFile = path.join(E2E_DIR, 'edge-' + debugPort + '.log');
  const out = fs.openSync(stderrFile, 'w');
  const proc = spawn(EDGE, [
    '--headless=new', '--disable-gpu', '--hide-scrollbars', '--no-first-run', '--no-default-browser-check', '--disable-extensions',
    '--disable-background-networking', '--disable-component-update', '--disable-sync', '--metrics-recording-only', '--mute-audio',
    '--window-size=1360,1000', '--remote-debugging-port=' + debugPort, '--user-data-dir=' + profileDir, '--disable-popup-blocking', 'about:blank'
  ], { stdio: ['ignore', out, out], windowsHide: true });
  fs.closeSync(out);
  try {
    const wsUrl = await waitForFn(async () => {
      if (proc.exitCode !== null) throw new Error('Edge 提前退出');
      try {
        const r = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
        if (!r.ok) return null;
        const list = await r.json();
        const page = list.find((t) => t.type === 'page');
        return page ? page.webSocketDebuggerUrl : null;
      } catch (e) { return null; }
    }, 20000, 200, 'Edge DevTools 端点（' + debugPort + '）');
    return { proc, wsUrl, debugPort, stderrFile };
  } catch (e) {
    try { log('Edge stderr: ' + fs.readFileSync(stderrFile, 'utf8').slice(-1200)); } catch (_) {}
    stopTree(proc); throw e;
  }
}
async function preparePage(edge, label) {
  const cdp = new CDP(edge.wsUrl, label);
  await cdp.connect();
  await cdp.send('Page.enable'); await cdp.send('Runtime.enable'); await cdp.send('Log.enable'); await cdp.send('DOM.enable');
  return cdp;
}
async function evaluate(cdp, expression, opts = {}) {
  const res = await cdp.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true, userGesture: opts.userGesture !== false }, 30000);
  if (res.exceptionDetails) {
    const d = res.exceptionDetails;
    throw new Error(cdp.label + ' 页面脚本异常：' + (d.exception && d.exception.description ? d.exception.description : d.text) + ' | ' + expression.slice(0, 140));
  }
  return res.result ? res.result.value : undefined;
}
function waitCond(cdp, expression, timeout, label) {
  return waitForFn(() => evaluate(cdp, expression), timeout, 120, (label || expression.slice(0, 60)));
}
async function screenshotFull(cdp, file) {
  const m = await cdp.send('Page.getLayoutMetrics');
  const cs = m.cssContentSize || m.contentSize;
  const r = await cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true, clip: { x: 0, y: 0, width: Math.ceil(cs.width), height: Math.ceil(cs.height), scale: 1 } }, 30000);
  fs.writeFileSync(file, Buffer.from(r.data, 'base64'));
  return { width: Math.ceil(cs.width), height: Math.ceil(cs.height) };
}
async function screenshotViewport(cdp, file) {
  const r = await cdp.send('Page.captureScreenshot', { format: 'png' }, 30000);
  fs.writeFileSync(file, Buffer.from(r.data, 'base64'));
}
async function setInputFiles(cdp, selector, files) {
  const doc = await cdp.send('DOM.getDocument', { depth: 1 });
  const q = await cdp.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector });
  if (!q.nodeId) throw new Error('没有找到文件输入框 ' + selector);
  await cdp.send('DOM.setFileInputFiles', { files: files.map((f) => path.resolve(f)), nodeId: q.nodeId });
}
const QUEUE_EXPR = `(() => {
  const items = [...document.querySelectorAll('#queue .qitem')].map(e => ({
    cls: e.className,
    name: (e.querySelector('.q-name') || {}).textContent || '',
    text: (e.querySelector('.q-text') || {}).textContent || '',
    pct: (e.querySelector('.q-pct') || {}).textContent || '',
    width: e.querySelector('.qbar i') ? e.querySelector('.qbar i').style.width : ''
  }));
  return {
    items, count: items.length,
    btn: document.querySelector('#sendBtn').textContent.trim(),
    btnDisabled: document.querySelector('#sendBtn').disabled,
    sendTo: document.querySelector('#sendTo').textContent.trim(),
    toasts: document.querySelector('#toasts').textContent,
    queueDisplay: getComputedStyle(document.querySelector('#queue')).display
  };
})()`;
const INBOX_EXPR = `(() => {
  return [...document.querySelectorAll('#inbox .item')].map(e => ({
    text: e.classList.contains('text'),
    name: (e.querySelector('.item-name') || {}).textContent || '',
    meta: (e.querySelector('.item-meta') || {}).textContent || '',
    body: (e.querySelector('.text-body') || {}).textContent || '',
    acts: [...e.querySelectorAll('.act')].map(a => ({ label: a.textContent.trim(), href: a.getAttribute('href') || '', target: a.getAttribute('target') || '', download: a.getAttribute('download') || '' }))
  }));
})()`;

/* ---------------- 主流程 ---------------- */
async function runMain() {
  fs.mkdirSync(SHOTS, { recursive: true });
  fs.mkdirSync(E2E_DIR, { recursive: true });
  const port = await freePort();
  const inbox = path.join(TMP, 'inbox_e2e');
  const srv = startServer(port, inbox);
  const edges = [];
  let desktop = null, mobile = null;
  try {
    const info = await waitServer(srv);
    const lanIp = (info.ips || []).find((ip) => !ip.startsWith('127.'));
    check(!!lanIp, '需要至少一个局域网 IPv4 地址', info.ips);
    const base = `http://127.0.0.1:${port}`;
    const phoneUrl = `http://${lanIp}:${port}/`;
    log(`[E2E] 服务端 ${base}，手机模拟访问 ${phoneUrl}`);

    // ---- 桌面浏览器 ----
    const dbgDesktop = await freePort();
    const edgeD = await launchEdge(dbgDesktop, path.join(TMP, 'edge-profile-desktop'));
    edges.push(edgeD.proc);
    desktop = await preparePage(edgeD, 'desktop');
    await desktop.send('Emulation.setDeviceMetricsOverride', { width: 1360, height: 1000, deviceScaleFactor: 1, mobile: false });
    await desktop.send('Page.navigate', { url: base + '/' });
    await waitCond(desktop, `document.readyState === 'complete' && !!document.querySelector('#connBtn.on')`, 15000, '电脑页面连接');
    const dInit = await evaluate(desktop, `(() => ({
      title: document.title,
      selfName: document.querySelector('#selfName').textContent,
      conn: document.querySelector('#connText').textContent,
      cards: [...document.querySelectorAll('#deviceList .device .dev-name')].map(e => e.textContent),
      empty: (document.querySelector('.dev-empty') || {}).textContent || '',
      inboxEmpty: !!document.querySelector('.inbox-empty'),
      footSave: document.querySelector('#footSave').textContent,
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      inboxSub: document.querySelector('#inboxSub').textContent
    }))()`);
    check(dInit.selfName === 'Windows 电脑', '电脑端默认名称', dInit);
    check(dInit.conn === '已连接', '电脑端 SSE 已连接', dInit);
    check(dInit.cards.length === 0 && dInit.empty.includes('还没有发现在线'), '电脑端初始应无其它设备', dInit);
    check(dInit.inboxEmpty, '收件箱初始为空', dInit);
    check(!dInit.footSave.includes('undefined') && !dInit.footSave.includes('null'), '本机保存目录文案有效', dInit);
    check(dInit.overflow <= 1, '电脑页面不应出现横向溢出', dInit.overflow);
    check(dInit.title === '啾快传 · 局域网不限速快传', '页面标题', dInit.title);
    log('  电脑页面初始化 OK：' + JSON.stringify({ self: dInit.selfName, cards: dInit.cards, overflow: dInit.overflow }));

    // ---- 手机浏览器（iPhone UA + 390x844 视口，经局域网 IP 访问）----
    const dbgMobile = await freePort();
    const edgeM = await launchEdge(dbgMobile, path.join(TMP, 'edge-profile-mobile'));
    edges.push(edgeM.proc);
    mobile = await preparePage(edgeM, 'mobile');
    await mobile.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true, screenWidth: 390, screenHeight: 844 });
    await mobile.send('Emulation.setUserAgentOverride', { userAgent: IPHONE_UA, platform: 'iPhone', acceptLanguage: 'zh-CN,zh;q=0.9' });
    await mobile.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
    await mobile.send('Page.navigate', { url: phoneUrl });
    await waitCond(mobile, `document.readyState === 'complete' && !!document.querySelector('#connBtn.on')`, 15000, '手机页面连接');
    await waitCond(mobile, `[...document.querySelectorAll('#deviceList .device')].some(e => e.textContent.includes('iPhone')) || document.querySelectorAll('#deviceList .device').length >= 2`, 5000, '手机看到电脑设备');
    const mInit = await evaluate(mobile, `(() => ({
      selfName: document.querySelector('#selfName').textContent,
      cards: [...document.querySelectorAll('#deviceList .device')].map(e => ({ name: e.querySelector('.dev-name').textContent, host: e.classList.contains('host'), kind: e.className })),
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      onlyMobileShown: getComputedStyle(document.querySelector('.only-mobile')).display !== 'none',
      onlyDesktopHidden: getComputedStyle(document.querySelector('.only-desktop')).display === 'none',
      viewport: window.innerWidth + 'x' + window.innerHeight,
      touch: navigator.maxTouchPoints
    }))()`);
    check(mInit.selfName === 'iPhone', '手机端默认名称应为 iPhone', mInit);
    const hostCard = mInit.cards.find((c) => c.host);
    check(!!hostCard && hostCard.name.includes('收件箱'), '手机应看到电脑常驻收件箱', mInit.cards);
    check(mInit.cards.some((c) => c.name === 'Windows 电脑'), '手机应看到电脑页面设备', mInit.cards);
    check(mInit.overflow <= 1, '手机页面不应出现横向溢出', mInit.overflow);
    check(mInit.onlyMobileShown && mInit.onlyDesktopHidden, '移动端文案切换', mInit);
    check(mInit.touch >= 1 && mInit.viewport === '390x844', '移动端模拟生效', mInit);
    // 电脑页面应实时发现 iPhone
    await waitCond(desktop, `[...document.querySelectorAll('#deviceList .device')].some(e => e.classList.contains('kind-phone') && e.querySelector('.dev-name').textContent === 'iPhone')`, 8000, '电脑发现 iPhone');
    log('  设备发现 OK：手机看到 ' + mInit.cards.map((c) => c.name).join(' / '));

    // ---- 手机选择“电脑收件箱”并多选发送：2 张图片 + 1 段真实 MP4 + 2 个文件 = 5 个文件 ----
    await evaluate(mobile, `document.querySelector('#deviceList .device.host').click()`);
    const sel = await evaluate(mobile, `(() => { const s = document.querySelector('#deviceList .device.selected'); return { host: !!s && s.classList.contains('host'), name: s ? s.querySelector('.dev-name').textContent : '', sendTo: document.querySelector('#sendTo').textContent }; })()`);
    check(sel.host && sel.sendTo.includes('发送到'), '手机已选中电脑收件箱', sel);
    await setInputFiles(mobile, '#mediaInput', [F.photo.path, F.photo2.path, F.videoClip.path]);
    await waitCond(mobile, `document.querySelectorAll('#queue .qitem').length === 3`, 5000, '相册多选图片/视频后队列出现');
    let q1 = await evaluate(mobile, QUEUE_EXPR);
    check(JSON.stringify(q1.items.map((i) => i.name)) === JSON.stringify([F.photo.name, F.photo2.name, F.videoClip.name]) && q1.btn === '发送 3 个文件' && !q1.btnDisabled, '两张图片 + 一段视频多选入队且可发送', q1);
    await setInputFiles(mobile, '#fileInput', [F.phoneTxt.path, F.phoneBig.path]);
    await waitCond(mobile, `document.querySelectorAll('#queue .qitem').length === 5`, 5000, '多选文件入队');
    q1 = await evaluate(mobile, QUEUE_EXPR);
    check(JSON.stringify(q1.items.map((i) => i.name)) === JSON.stringify([F.photo.name, F.photo2.name, F.videoClip.name, F.phoneTxt.name, F.phoneBig.name]), '队列文件名与顺序', q1.items);
    check(q1.btn === '发送 5 个文件' && !q1.btnDisabled, '发送按钮状态', q1);
    const tStart = Date.now();
    await evaluate(mobile, `document.querySelector('#sendBtn').click()`);
    // 采样上传中的进度态（160MB 需要一点时间）
    let sawProgress = false, progressSnap = null;
    try {
      await waitForFn(() => evaluate(mobile, `(() => {
        const busy = document.querySelectorAll('#queue .qitem:not(.done):not(.error) .q-sub').length > 0;
        const withSpeed = [...document.querySelectorAll('#queue .qitem .q-sub')].some(e => e.textContent.includes('/s'));
        return busy && withSpeed && document.querySelector('#sendBtn').disabled;
      })()`), 12000, 40, '上传进度出现');
      sawProgress = true;
      progressSnap = await evaluate(mobile, QUEUE_EXPR);
      await screenshotViewport(mobile, path.join(E2E_DIR, 'mobile-sending.png'));
    } catch (e) { log('  [提示] 未捕捉到上传中瞬间：' + e.message); }
    await waitCond(mobile, `document.querySelector('#toasts').textContent.includes('全部送达 5 个文件')`, 90000, '手机端 5 个文件上传完成');
    const uploadMs = Date.now() - tStart;
    const qDone = await evaluate(mobile, QUEUE_EXPR);
    check(qDone.items.filter((i) => i.cls.includes('done')).length === 5 && qDone.items.every((i) => !i.cls.includes('error')), '手机端 5 项均完成', qDone);
    check(qDone.items.every((i) => i.text.includes('已送到') && i.text.includes('均速') && i.pct === '✓'), '完成态文案与均速', qDone.items);
    check(qDone.items.every((i) => i.text.includes('SHA-256 无损校验通过')), '手机端每一项发送完成后均显示 SHA-256 无损校验通过', qDone.items.map((i) => i.text));
    await screenshotViewport(mobile, path.join(E2E_DIR, 'mobile-upload-done.png'));
    log(`  手机 → 电脑收件箱：5 个文件（2 张图片 + 1 段 MP4 + 2 个文件）完成，用时 ${(uploadMs / 1000).toFixed(2)} s，进度态捕获=${sawProgress}` + (progressSnap ? '，示例：' + (progressSnap.items.find((i) => i.text.includes('/s')) || {}).text : ''));
    artifacts.mobileUploadMs = uploadMs;
    artifacts.sawProgress = sawProgress;
    artifacts.progressSample = progressSnap ? progressSnap.items.map((i) => ({ name: i.name, text: i.text, pct: i.pct })) : null;

    // 电脑端实时收件
    await waitForFn(async () => (await evaluate(desktop, INBOX_EXPR)).length === 5, 15000, 150, '电脑端收件箱出现 5 个文件');
    const dInbox1 = await evaluate(desktop, INBOX_EXPR);
    for (const key of ['photo', 'photo2', 'videoClip', 'phoneTxt', 'phoneBig']) {
      const it = dInbox1.find((x) => x.name === F[key].name);
      check(!!it, '电脑收件箱应包含 ' + F[key].name, dInbox1.map((x) => x.name));
      check(it.meta.includes('iPhone 发来') && it.meta.includes('电脑收件箱'), '电脑端收件来源与标签', it);
      check(it.acts.some((a) => a.label === '保存') && it.acts.some((a) => a.label === '打开文件夹'), '电脑端操作按钮', it.acts);
      check(it.meta.includes('SHA-256 无损校验'), '电脑端收件箱应显示 SHA-256 无损校验标签：' + F[key].name, it.meta);
      if (['photo', 'photo2', 'videoClip'].includes(key)) check(it.acts.some((a) => a.label === '预览'), '图片/视频应有预览按钮', it.acts);
    }
    // 落盘文件哈希
    const stored = walkFiles(inbox);
    for (const key of ['photo', 'photo2', 'videoClip', 'phoneTxt', 'phoneBig']) {
      const hit = stored.filter((p) => path.basename(p) === F[key].name);
      check(hit.length === 1, '硬盘上应恰有一份 ' + F[key].name, hit);
      check(sha256File(hit[0]) === F[key].sha256, '硬盘文件哈希不一致：' + F[key].name);
    }
    log('  电脑端实时收件 & 硬盘落盘哈希校验 OK');

    // ---- 电脑 → 手机 ----
    await evaluate(desktop, `[...document.querySelectorAll('#deviceList .device')].find(e => e.querySelector('.dev-name').textContent === 'iPhone').click()`);
    const dSel = await evaluate(desktop, `(() => { const s = document.querySelector('#deviceList .device.selected'); return { name: s ? s.querySelector('.dev-name').textContent : '', sendTo: document.querySelector('#sendTo').textContent }; })()`);
    check(dSel.name === 'iPhone' && dSel.sendTo.includes('发送到：iPhone'), '电脑选中 iPhone', dSel);
    await setInputFiles(desktop, '#fileInput', [F.desktopDoc.path, F.desktopBig.path]);
    await waitCond(desktop, `document.querySelectorAll('#queue .qitem').length === 2`, 5000, '电脑端文件入队');
    let dq = await evaluate(desktop, QUEUE_EXPR);
    check(dq.btn === '发送 2 个文件' && !dq.btnDisabled && dq.items.every((i) => i.name), '电脑端队列状态', dq);
    await evaluate(desktop, `document.querySelector('#sendBtn').click()`);
    await waitCond(desktop, `document.querySelector('#toasts').textContent.includes('全部送达 2 个文件')`, 60000, '电脑端 2 个文件上传完成');
    const dDone = await evaluate(desktop, QUEUE_EXPR);
    check(dDone.items.filter((i) => i.cls.includes('done')).length === 2, '电脑端上传完成态', dDone);

    await waitCond(mobile, `document.querySelectorAll('#inbox .item').length === 2`, 15000, '手机端收件箱出现 2 个文件');
    const mInbox = await evaluate(mobile, INBOX_EXPR);
    for (const key of ['desktopDoc', 'desktopBig']) {
      const it = mInbox.find((x) => x.name === F[key].name);
      check(!!it, '手机收件箱应包含 ' + F[key].name, mInbox.map((x) => x.name));
      check(it.meta.includes('Windows 电脑 发来'), '手机收到文件的来源', it);
      check(it.acts.some((a) => a.label === '保存' && a.download === F[key].name) && it.acts.some((a) => a.label === '预览'), '手机端操作按钮', it);
      check(!it.acts.some((a) => a.label === '打开文件夹'), '手机端不应显示打开文件夹按钮', it.acts);
      const pv = it.acts.find((a) => a.label === '预览');
      check(pv.href.includes('inline=1') && pv.target === '_blank', '预览链接属性', pv);
    }
    // 手机端真实浏览器下载 30MB 文件
    const dlDir = path.join(TMP, 'e2e-downloads');
    fs.rmSync(dlDir, { recursive: true, force: true }); fs.mkdirSync(dlDir, { recursive: true });
    try { await mobile.send('Page.setDownloadBehavior', { behavior: 'allow', downloadPath: dlDir }); }
    catch (e) { await mobile.send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: dlDir, eventsEnabled: true }); }
    const href = await evaluate(mobile, `(() => {
      const it = [...document.querySelectorAll('#inbox .item')].find(e => (e.querySelector('.item-name') || {}).textContent === ${JSON.stringify(F.desktopBig.name)});
      const a = [...it.querySelectorAll('a.act')].find(x => x.textContent.trim() === '保存');
      a.click();
      return a.href;
    })()`, { userGesture: true });
    check(/\/api\/download\/[0-9a-f]{32}$/.test(new URL(href).pathname), '下载链接格式', href);
    let dlFile = null;
    await waitForFn(() => {
      const files = fs.readdirSync(dlDir).filter((f) => !f.endsWith('.crdownload') && !f.endsWith('.tmp'));
      for (const f of files) {
        const p = path.join(dlDir, f);
        if (fs.existsSync(p) && sha256File(p) === F.desktopBig.sha256) { dlFile = f; return true; }
      }
      return false;
    }, 30000, 250, '手机端保存 30MB 文件完成');
    check(dlFile === F.desktopBig.name || dlFile.length > 0, '下载文件名', dlFile);
    log('  手机端真实浏览器下载 OK：' + dlFile + '（sha256 与源文件一致）');
    artifacts.mobileDownload = { name: dlFile, sha256Matched: true };
    // 预览接口（在页面里实际 GET 一次 inline 地址）
    const pvCheck = await evaluate(mobile, `(async () => {
      const it = [...document.querySelectorAll('#inbox .item')].find(e => (e.querySelector('.item-name') || {}).textContent === ${JSON.stringify(F.desktopBig.name)});
      const a = [...it.querySelectorAll('a.act')].find(x => x.textContent.trim() === '预览');
      const r = await fetch(a.href);
      const b = await r.arrayBuffer();
      return { status: r.status, type: r.headers.get('content-type'), disposition: r.headers.get('content-disposition'), len: b.byteLength, target: a.target };
    })()`);
    check(pvCheck.status === 200 && pvCheck.type === 'video/mp4' && pvCheck.disposition.startsWith('inline') && pvCheck.len === F.desktopBig.size, '视频预览响应', pvCheck);
    check(pvCheck.target === '_blank', '预览在新标签打开', pvCheck);
    log('  手机端预览响应 OK：' + JSON.stringify(pvCheck));

    // ---- 手机 → 电脑页面（定向设备）+ 文字 ----
    const before = (await evaluate(desktop, INBOX_EXPR)).length;
    await evaluate(mobile, `[...document.querySelectorAll('#deviceList .device')].find(e => !e.classList.contains('host') && e.querySelector('.dev-name').textContent === 'Windows 电脑').click()`);
    const sel2 = await evaluate(mobile, `(() => { const s = document.querySelector('#deviceList .device.selected'); return { host: s.classList.contains('host'), name: s.querySelector('.dev-name').textContent }; })()`);
    check(!sel2.host && sel2.name === 'Windows 电脑', '手机切换到电脑页面设备', sel2);
    const xssText = '你好，电脑！\n第二行：<b>不应被解析</b> & <img src=x onerror="window.__xss=1">\nhttps://example.com/?a=1&b=2 🔗';
    await evaluate(mobile, `(() => { const ta = document.querySelector('#textInput'); ta.value = ${JSON.stringify(xssText)}; ta.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
    const tb = await evaluate(mobile, `({ disabled: document.querySelector('#sendTextBtn').disabled, btn: document.querySelector('#sendTextBtn').textContent.trim() })`);
    check(!tb.disabled, '有接收方和文字时发送按钮可用', tb);
    await evaluate(mobile, `document.querySelector('#sendTextBtn').click()`);
    await waitForFn(async () => (await evaluate(desktop, INBOX_EXPR)).length === before + 1, 10000, 120, '电脑端收到文字');
    const afterText = await evaluate(desktop, INBOX_EXPR);
    const tItem = afterText.find((x) => x.text);
    check(!!tItem && tItem.body === xssText, '文字原样送达', tItem);
    check(tItem.name === 'iPhone 的消息' && tItem.acts.some((a) => a.label === '复制文字'), '文字消息头部与复制按钮', tItem);
    const xssState = await evaluate(desktop, `({ xss: window.__xss === undefined ? null : window.__xss, bold: document.querySelectorAll('#inbox .text-body b, #inbox .text-body img').length, ta: document.querySelector('#textInput').value })`);
    check(xssState.xss === null && xssState.bold === 0, '文字中的 HTML 不应被解析执行', xssState);
    await waitCond(mobile, `document.querySelector('#textInput').value === ''`, 5000, '手机端输入框发送后清空');
    log('  手机 → 电脑页面文字速递 OK（HTML 已转义，无脚本执行）');

    // 手机 → 电脑页面：图片
    await setInputFiles(mobile, '#fileInput', [F.phoneToDesktop.path]);
    await waitCond(mobile, `document.querySelectorAll('#queue .qitem:not(.done)').length >= 1`, 5000, '手机端新文件入队');
    await waitCond(mobile, `!document.querySelector('#sendBtn').disabled`, 5000, '手机端定向发送按钮可用');
    const mq2 = await evaluate(mobile, QUEUE_EXPR);
    check(mq2.btn === '发送 1 个文件', '手机端第二批发送按钮文案', mq2);
    await evaluate(mobile, `document.querySelector('#sendBtn').click()`);
    await waitCond(mobile, `document.querySelector('#toasts').textContent.includes('全部送达 1 个文件')`, 30000, '手机端定向文件发送完成');
    await waitForFn(async () => (await evaluate(desktop, INBOX_EXPR)).length === before + 2, 15000, 150, '电脑端收到定向文件');
    const allInbox = await evaluate(desktop, INBOX_EXPR);
    const gotFile = allInbox.find((x) => x.name === F.phoneToDesktop.name);
    check(!!gotFile && gotFile.meta.includes('iPhone 发来') && !gotFile.meta.includes('电脑收件箱'), '定向发给电脑页面的文件不应标记为收件箱', gotFile);
    const hit2 = walkFiles(inbox).filter((p) => path.basename(p) === F.phoneToDesktop.name);
    check(hit2.length === 1 && sha256File(hit2[0]) === F.phoneToDesktop.sha256, '定向文件落盘哈希');
    log('  手机 → 电脑页面图片 OK；电脑端收件箱共 ' + allInbox.length + ' 条');

    // ---- 二维码弹窗 ----
    await evaluate(desktop, `document.querySelector('#qrOpen').click()`);
    await waitCond(desktop, `document.querySelector('#qrModal').classList.contains('show') && !!document.querySelector('#qrBox svg')`, 8000, '二维码弹窗渲染');
    const qrInfo = await evaluate(desktop, `(() => {
      const box = document.querySelector('#qrBox').getBoundingClientRect();
      return { url: document.querySelector('#qrUrlCode').textContent, pinNoteShown: getComputedStyle(document.querySelector('#qrPinNote')).display !== 'none', chips: [...document.querySelectorAll('#qrChips .chip')].map(e => e.textContent), warnShown: getComputedStyle(document.querySelector('#qrWarn')).display !== 'none', rect: { x: box.x, y: box.y, width: box.width, height: box.height }, modalOpen: document.body.classList.contains('modal-open'), svgPathLen: (document.querySelector('#qrBox svg path') || { getAttribute: () => '' }).getAttribute('d').length };
    })()`);
    check(qrInfo.url === phoneUrl, '二维码链接应为本机局域网地址', qrInfo);
    check(!qrInfo.warnShown && !qrInfo.pinNoteShown && qrInfo.svgPathLen > 100, '二维码渲染状态', qrInfo);
    await screenshotViewport(desktop, path.join(E2E_DIR, 'qr-modal.png'));
    const qrShot = await desktop.send('Page.captureScreenshot', { format: 'png', clip: { x: qrInfo.rect.x, y: qrInfo.rect.y, width: qrInfo.rect.width, height: qrInfo.rect.height, scale: 1 } }, 20000);
    fs.writeFileSync(path.join(E2E_DIR, 'qr-box.png'), Buffer.from(qrShot.data, 'base64'));
    artifacts.qr = { url: qrInfo.url, image: path.join(E2E_DIR, 'qr-box.png') };
    await evaluate(desktop, `document.querySelector('#qrClose').click()`);
    await waitCond(desktop, `!document.querySelector('#qrModal').classList.contains('show')`, 3000, '关闭二维码弹窗');
    log('  二维码弹窗 OK：' + qrInfo.url + '，已截取二维码像素供 OpenCV 解码');

    // ---- 最终 UI / 截图 ----
    await sleep(900);
    const dOverflow = await evaluate(desktop, `document.documentElement.scrollWidth - window.innerWidth`);
    const mOverflow = await evaluate(mobile, `document.documentElement.scrollWidth - window.innerWidth`);
    check(dOverflow <= 1 && mOverflow <= 1, '最终页面无横向溢出', { dOverflow, mOverflow });
    const dFinal = await screenshotFull(desktop, path.join(E2E_DIR, 'desktop-debug.png'));
    const mFinal = await screenshotFull(mobile, path.join(E2E_DIR, 'mobile-debug.png'));
    artifacts.screenshots = { desktop: dFinal, mobile: mFinal };
    log('  最终截图：desktop ' + JSON.stringify(dFinal) + ' / mobile ' + JSON.stringify(mFinal));
    const dInboxFinal = await evaluate(desktop, INBOX_EXPR);
    const mInboxFinal = await evaluate(mobile, INBOX_EXPR);
    artifacts.counts = { desktopInbox: dInboxFinal.length, mobileInbox: mInboxFinal.length };
    check(dInboxFinal.length === 7 && mInboxFinal.length === 2, '最终收件数量', artifacts.counts);
    check(desktop.errors.length === 0, '桌面页面不应有 JS 异常/控制台错误', desktop.errors);
    check(mobile.errors.length === 0, '手机页面不应有 JS 异常/控制台错误', mobile.errors);
    artifacts.mainOk = true;
    log('MAIN E2E PASSED');
  } catch (e) {
    artifacts.mainOk = false; artifacts.mainError = String(e && e.stack || e);
    try { if (desktop) { log('desktop.errors=' + JSON.stringify(desktop.errors)); await screenshotViewport(desktop, path.join(E2E_DIR, 'failure-desktop.png')); } } catch (_) {}
    try { if (mobile) { log('mobile.errors=' + JSON.stringify(mobile.errors)); log('mobile state=' + JSON.stringify(await evaluate(mobile, `({conn: document.querySelector('#connText').textContent, queue: document.querySelector('#queue').innerText, toasts: document.querySelector('#toasts').innerText, inbox: document.querySelector('#inbox').innerText.slice(0,500)})`))); await screenshotViewport(mobile, path.join(E2E_DIR, 'failure-mobile.png')); } } catch (_) {}
    throw e;
  } finally {
    for (const proc of edges) stopTree(proc);
    stopTree(srv.proc);
    artifacts.serverLogTail = srv.lines.join('').split(/\r?\n/).slice(-30);
    fs.writeFileSync(path.join(E2E_DIR, 'result.json'), JSON.stringify(artifacts, null, 1), 'utf8');
  }
}

/* ---------------- 口令模式 UI ---------------- */
async function runPin() {
  const PIN = '135790';
  const port = await freePort();
  const inbox = path.join(TMP, 'inbox_e2e_pin');
  const srv = startServer(port, inbox, ['--pin', PIN]);
  const edges = [];
  let page = null, magic = null;
  try {
    const info = await waitServer(srv);
    const lanIp = (info.ips || []).find((ip) => !ip.startsWith('127.'));
    const base = `http://127.0.0.1:${port}`;
    log('[E2E·PIN] 口令模式启动：' + base);
    const edge = await launchEdge(await freePort(), path.join(TMP, 'edge-profile-pin'));
    edges.push(edge.proc);
    page = await preparePage(edge, 'pin');
    await page.send('Emulation.setDeviceMetricsOverride', { width: 1360, height: 1000, deviceScaleFactor: 1, mobile: false });
    await page.send('Page.navigate', { url: base + '/' });
    await waitCond(page, `document.querySelector('#pinModal').classList.contains('show')`, 10000, '口令弹窗出现');
    check((await evaluate(page, `document.querySelector('#connBtn').classList.contains('on')`)) === false, '未输入口令前不应连接');
    // 错误口令
    await evaluate(page, `(() => { document.querySelector('#pinInput').value = '000000'; document.querySelector('#pinSubmit').click(); return true; })()`);
    await waitForFn(() => evaluate(page, `document.querySelector('#pinModal').classList.contains('show') && document.querySelector('#pinMsg').textContent.includes('口令不正确')`), 8000, 120, '错误口令提示');
    check((await evaluate(page, `document.querySelector('#connBtn').classList.contains('on')`)) === false, '错误口令不应连接');
    // 正确口令
    await evaluate(page, `(() => { document.querySelector('#pinInput').value = ${JSON.stringify(PIN)}; document.querySelector('#pinSubmit').click(); return true; })()`);
    await waitCond(page, `!!document.querySelector('#connBtn.on') && !document.querySelector('#pinModal').classList.contains('show')`, 10000, '正确口令后连接');
    check((await evaluate(page, `localStorage.getItem('jiufast.pin')`)) === PIN, '口令写入 localStorage');
    // 携带口令的下载 / 预览链接
    const r = await fetch(`http://127.0.0.1:${port}/api/upload/direct?to=host&name=${encodeURIComponent('口令测试.txt')}&size=5&from=someone1234`, { method: 'PUT', headers: { 'X-Pin': PIN }, body: 'hello' });
    check(r.ok, 'PIN 服务端上传测试文件', r.status);
    await waitForFn(async () => (await evaluate(page, INBOX_EXPR)).length === 1, 8000, 120, 'PIN 页收到文件');
    const item = (await evaluate(page, INBOX_EXPR))[0];
    check(item.acts.some((a) => a.label === '保存' && a.href.includes('pin=' + PIN)) && item.acts.some((a) => a.label === '预览' && a.href.includes('inline=1') && a.href.includes('pin=' + PIN)), '下载/预览链接携带口令', item.acts);
    const dl = await evaluate(page, `(async () => { const a = [...document.querySelectorAll('#inbox a.act')].find(x => x.textContent.trim() === '保存'); const r = await fetch(a.href); return { status: r.status, text: await r.text() }; })()`);
    check(dl.status === 200 && dl.text === 'hello', '带口令下载成功', dl);
    // 二维码携带口令
    await evaluate(page, `document.querySelector('#qrOpen').click()`);
    await waitCond(page, `document.querySelector('#qrModal').classList.contains('show') && !!document.querySelector('#qrBox svg')`, 8000, 'PIN 二维码渲染');
    const qr = await evaluate(page, `({ url: document.querySelector('#qrUrlCode').textContent, noteShown: getComputedStyle(document.querySelector('#qrPinNote')).display !== 'none' })`);
    check(qr.url === `http://${lanIp}:${port}/?pin=${PIN}` && qr.noteShown, '口令二维码链接与提示', qr);
    await evaluate(page, `document.querySelector('#qrClose').click()`);
    artifacts.pin = { promptShown: true, wrongPinRejected: true, correctPinConnected: true, qrUrlIncludesPin: true, downloadLinksIncludePin: true };
    stopTree(edge.proc);
    // ?pin= 魔法链接：全新浏览器配置，直接扫码即用
    const edge2 = await launchEdge(await freePort(), path.join(TMP, 'edge-profile-pinlink'));
    edges.push(edge2.proc);
    magic = await preparePage(edge2, 'pinlink');
    await magic.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true, screenWidth: 390, screenHeight: 844 });
    await magic.send('Emulation.setUserAgentOverride', { userAgent: IPHONE_UA, platform: 'iPhone', acceptLanguage: 'zh-CN,zh;q=0.9' });
    await magic.send('Page.navigate', { url: `http://127.0.0.1:${port}/?pin=${PIN}` });
    await waitCond(magic, `document.readyState === 'complete' && !!document.querySelector('#connBtn.on')`, 12000, '魔法链接自动登录');
    const st = await evaluate(magic, `({ search: location.search, pin: localStorage.getItem('jiufast.pin'), modal: document.querySelector('#pinModal').classList.contains('show'), self: document.querySelector('#selfName').textContent })`);
    check(st.search === '' && st.pin === PIN && !st.modal && st.self === 'iPhone', '?pin= 自动登录并清理地址栏', st);
    artifacts.pin.magicLinkOk = true;
    log('PIN E2E PASSED');
  } catch (e) {
    artifacts.pin = artifacts.pin || {}; artifacts.pin.ok = false; artifacts.pin.error = String(e && e.stack || e);
    try { if (page) log('pin page errors=' + JSON.stringify(page.errors)); } catch (_) {}
    throw e;
  } finally {
    for (const proc of edges) stopTree(proc);
    stopTree(srv.proc);
    fs.writeFileSync(path.join(E2E_DIR, 'result.json'), JSON.stringify(artifacts, null, 1), 'utf8');
  }
}

/* ---------------- 干净的文档截图流程（独立的新服务端 / 浏览器配置） ---------------- */
async function runDocs() {
  log('[DOCS] 采集干净的桌面 / 手机界面截图');
  const port = await freePort();
  const inbox = path.join(TMP, 'inbox_docs');
  const srv = startServer(port, inbox);
  const edges = [];
  let desktop = null, mobile = null;
  try {
    const info = await waitServer(srv);
    const lanIp = (info.ips || []).find((ip) => !ip.startsWith('127.'));
    check(!!lanIp, '需要局域网地址');
    const base = `http://127.0.0.1:${port}`;
    const phoneUrl = `http://${lanIp}:${port}/`;
    const edgeD = await launchEdge(await freePort(), path.join(TMP, 'edge-profile-docs-desktop'));
    edges.push(edgeD.proc);
    desktop = await preparePage(edgeD, 'docs-desktop');
    await desktop.send('Emulation.setDeviceMetricsOverride', { width: 1360, height: 1000, deviceScaleFactor: 1, mobile: false });
    await desktop.send('Page.navigate', { url: base + '/' });
    await waitCond(desktop, `document.readyState === 'complete' && !!document.querySelector('#connBtn.on')`, 15000, '文档截图：电脑页面连接');

    const edgeM = await launchEdge(await freePort(), path.join(TMP, 'edge-profile-docs-mobile'));
    edges.push(edgeM.proc);
    mobile = await preparePage(edgeM, 'docs-mobile');
    await mobile.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true, screenWidth: 390, screenHeight: 844 });
    await mobile.send('Emulation.setUserAgentOverride', { userAgent: IPHONE_UA, platform: 'iPhone', acceptLanguage: 'zh-CN,zh;q=0.9' });
    await mobile.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
    await mobile.send('Page.navigate', { url: phoneUrl });
    await waitCond(mobile, `document.readyState === 'complete' && !!document.querySelector('#connBtn.on')`, 15000, '文档截图：手机页面连接');
    await waitCond(mobile, `document.querySelectorAll('#deviceList .device').length >= 2`, 6000, '文档截图：手机发现电脑');
    await waitCond(desktop, `[...document.querySelectorAll('#deviceList .device .dev-name')].some(e => e.textContent === 'iPhone')`, 6000, '文档截图：电脑发现 iPhone');

    // 手机 → 电脑收件箱：照片 + 视频
    await evaluate(mobile, `document.querySelector('#deviceList .device.host').click()`);
    await setInputFiles(mobile, '#mediaInput', [F.photo.path]);
    await waitCond(mobile, `document.querySelectorAll('#queue .qitem').length === 1`, 5000, '文档截图：照片入队');
    await setInputFiles(mobile, '#fileInput', [F.phoneBig.path]);
    await waitCond(mobile, `document.querySelectorAll('#queue .qitem').length === 2`, 5000, '文档截图：视频入队');
    await evaluate(mobile, `document.querySelector('#sendBtn').click()`);
    await waitCond(mobile, `document.querySelector('#toasts').textContent.includes('全部送达 2 个文件')`, 60000, '文档截图：手机上传完成');
    await waitForFn(async () => (await evaluate(desktop, INBOX_EXPR)).length === 2, 10000, 120, '文档截图：电脑收到 2 个文件');

    // 电脑 → 手机：文档 + 视频
    await evaluate(desktop, `[...document.querySelectorAll('#deviceList .device')].find(e => e.querySelector('.dev-name').textContent === 'iPhone').click()`);
    await setInputFiles(desktop, '#fileInput', [F.desktopDoc.path, F.desktopBig.path]);
    await waitCond(desktop, `document.querySelectorAll('#queue .qitem').length === 2`, 5000, '文档截图：电脑端入队');
    await evaluate(desktop, `document.querySelector('#sendBtn').click()`);
    await waitCond(desktop, `document.querySelector('#toasts').textContent.includes('全部送达 2 个文件')`, 60000, '文档截图：电脑上传完成');
    await waitCond(mobile, `document.querySelectorAll('#inbox .item').length === 2`, 10000, '文档截图：手机收到 2 个文件');

    // 手机 → 电脑页面：一段友好的文字
    await evaluate(mobile, `[...document.querySelectorAll('#deviceList .device')].find(e => !e.classList.contains('host') && e.querySelector('.dev-name').textContent === 'Windows 电脑').click()`);
    const friendly = '照片和视频都收到啦，谢谢！🎉\n今晚 8 点老地方见～';
    await evaluate(mobile, `(() => { const ta = document.querySelector('#textInput'); ta.value = ${JSON.stringify(friendly)}; ta.dispatchEvent(new Event('input', { bubbles: true })); document.querySelector('#sendTextBtn').click(); return true; })()`);
    await waitForFn(async () => (await evaluate(desktop, INBOX_EXPR)).some((x) => x.text && x.body === friendly), 10000, 120, '文档截图：电脑收到友好文字');
    await waitCond(mobile, `document.querySelector('#textInput').value === ''`, 5000, '文档截图：手机输入框清空');
    // 重新选中“电脑收件箱”，让移动端设备条回到最左且首卡选中
    await evaluate(mobile, `document.querySelector('#deviceList .device.host').click()`);
    // 等所有提示消失、已完成队列自动清理
    await waitForFn(async () => {
      const d = await evaluate(desktop, `document.querySelector('#toasts').children.length === 0 && document.querySelectorAll('#queue .qitem').length === 0`);
      const m = await evaluate(mobile, `document.querySelector('#toasts').children.length === 0 && document.querySelectorAll('#queue .qitem').length === 0`);
      return d && m;
    }, 18000, 250, '文档截图：等待提示与队列清空');
    await sleep(400);
    const dInbox = await evaluate(desktop, INBOX_EXPR);
    const mInbox = await evaluate(mobile, INBOX_EXPR);
    check(dInbox.length === 3 && dInbox[0].text && dInbox[0].body === friendly, '文档截图：电脑端收件箱内容', dInbox.map((x) => x.name));
    check(mInbox.length === 2 && mInbox.every((x) => !x.text), '文档截图：手机端收件箱内容', mInbox.map((x) => x.name));
    check(desktop.errors.length === 0 && mobile.errors.length === 0, '文档截图页面无 JS 错误', { d: desktop.errors, m: mobile.errors });
    const dSize = await screenshotFull(desktop, path.join(SHOTS, 'desktop.png'));
    const mSize = await screenshotFull(mobile, path.join(SHOTS, 'mobile.png'));
    // 干净的二维码弹窗截图
    await evaluate(desktop, `document.querySelector('#qrOpen').click()`);
    await waitCond(desktop, `document.querySelector('#qrModal').classList.contains('show') && !!document.querySelector('#qrBox svg')`, 8000, '文档截图：二维码弹窗');
    const qrUrl = await evaluate(desktop, `document.querySelector('#qrUrlCode').textContent`);
    check(qrUrl === phoneUrl, '文档截图：二维码 URL', qrUrl);
    await screenshotViewport(desktop, path.join(SHOTS, 'qr-modal.png'));
    await evaluate(desktop, `document.querySelector('#qrClose').click()`);
    artifacts.docs = { desktop: dSize, mobile: mSize, qrUrl, desktopInbox: dInbox.length, mobileInbox: mInbox.length };
    log('DOCS SHOTS PASSED: desktop ' + JSON.stringify(dSize) + ', mobile ' + JSON.stringify(mSize));
  } catch (e) {
    artifacts.docs = artifacts.docs || {}; artifacts.docs.ok = false; artifacts.docs.error = String(e && e.stack || e);
    try { if (desktop) log('docs desktop.errors=' + JSON.stringify(desktop.errors)); } catch (_) {}
    try { if (mobile) { log('docs mobile.errors=' + JSON.stringify(mobile.errors)); await screenshotViewport(mobile, path.join(E2E_DIR, 'docs-failure-mobile.png')); } } catch (_) {}
    try { if (desktop) await screenshotViewport(desktop, path.join(E2E_DIR, 'docs-failure-desktop.png')); } catch (_) {}
    throw e;
  } finally {
    for (const proc of edges) stopTree(proc);
    stopTree(srv.proc);
    artifacts.serverLogTailDocs = srv.lines.join('').split(/\r?\n/).slice(-18);
    fs.writeFileSync(path.join(E2E_DIR, 'result.json'), JSON.stringify(artifacts, null, 1), 'utf8');
  }
}

let failed = false;
try { await runMain(); } catch (e) { failed = true; console.error('MAIN E2E FAILED:\n' + (e.stack || e)); }
try { await runPin(); } catch (e) { failed = true; console.error('PIN E2E FAILED:\n' + (e.stack || e)); }
try { await runDocs(); } catch (e) { failed = true; console.error('DOCS SHOTS FAILED:\n' + (e.stack || e)); }
process.exit(failed ? 1 : 0);
