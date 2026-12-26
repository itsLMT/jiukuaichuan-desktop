// 实测 Electron 独立桌面窗口：页面加载、二维码打开耗时、接口延迟，并保存界面截图
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PROJECT = path.dirname(HERE);
const debugPort = Number(process.argv[2] || 9333);
const outShot = process.argv[3] || path.join(PROJECT, 'screenshots', 'desktop-electron.png');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function pickPage() {
  const end = Date.now() + 15000;
  while (Date.now() < end) {
    try {
      const r = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
      const list = await r.json();
      const p = list.find((t) => t.type === 'page' && t.url.startsWith('http://127.0.0.1:'));
      if (p) return p;
    } catch (e) {}
    await sleep(150);
  }
  throw new Error('未找到 Electron 页面调试目标');
}

const page = await pickPage();
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { ws.addEventListener('open', resolve, { once: true }); ws.addEventListener('error', reject, { once: true }); });
let seq = 0;
const pending = new Map();
const errors = [];
ws.addEventListener('message', (ev) => {
  const msg = JSON.parse(typeof ev.data === 'string' ? ev.data : Buffer.from(ev.data).toString('utf8'));
  if (msg.id !== undefined) {
    const p = pending.get(msg.id); if (!p) return;
    pending.delete(msg.id); clearTimeout(p.timer);
    if (msg.error) p.reject(new Error(msg.error.message)); else p.resolve(msg.result);
  } else if (msg.method === 'Runtime.exceptionThrown') {
    const d = msg.params.exceptionDetails; errors.push('EXCEPTION: ' + (d.exception && d.exception.description ? d.exception.description : d.text));
  } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
    errors.push('CONSOLE.ERROR: ' + msg.params.args.map((a) => a.value !== undefined ? a.value : a.description).join(' '));
  }
});
function send(method, params = {}, timeoutMs = 30000) {
  const id = ++seq;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('CDP 超时 ' + method)); }, timeoutMs);
    pending.set(id, { resolve, reject, timer });
    ws.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const res = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true, userGesture: true });
  if (res.exceptionDetails) throw new Error('页面异常：' + (res.exceptionDetails.exception && res.exceptionDetails.exception.description || res.exceptionDetails.text));
  return res.result ? res.result.value : undefined;
}
await send('Runtime.enable'); await send('Page.enable');
const end = Date.now() + 15000;
let ready = false;
while (Date.now() < end) {
  ready = await evaluate(`document.readyState === 'complete' && !!document.querySelector('#connBtn.on') && !!document.querySelector('.brand-mark img') && document.querySelector('.brand-mark img').complete`);
  if (ready) break;
  await sleep(120);
}
if (!ready) throw new Error('页面未在限定时间内就绪');
const basic = await evaluate(`(() => ({
  title: document.title, url: location.href,
  uaHasElectron: /Electron\\//.test(navigator.userAgent),
  iconLoaded: document.querySelector('.brand-mark img').naturalWidth > 0,
  iconWidth: document.querySelector('.brand-mark img').naturalWidth,
  selfName: document.querySelector('#selfName').textContent,
  conn: document.querySelector('#connText').textContent,
  hasWindowControls: !!window.opener,
  devNote: (document.querySelector('.dev-note') || {}).textContent || '',
  mediaMultiple: document.querySelector('#mediaInput').multiple,
  mediaAccept: document.querySelector('#mediaInput').getAttribute('accept'),
  fileMultiple: document.querySelector('#fileInput').multiple,
  losslessCopy: document.querySelector('.send-panel .panel-sub').textContent,
  viewport: window.innerWidth + 'x' + window.innerHeight
}))()`);
// 连续 5 次点击打开二维码，记录同步 DOM 耗时与首帧耗时
const runs = [];
for (let i = 0; i < 5; i++) {
  if (i === 0) await evaluate(`document.querySelector('#qrOpen').click(); document.querySelector('#qrClose').click(); true`);
  const one = await evaluate(`(() => new Promise((resolve) => {
    const t0 = performance.now();
    document.querySelector('#qrOpen').click();
    const tDom = performance.now();
    const box = document.querySelector('#qrBox');
    const sync = { domMs: +(tDom - t0).toFixed(3), hasSvgNow: !!box.querySelector('svg'), spinnerNow: !!box.querySelector('.spinner') };
    requestAnimationFrame(() => {
      const tFrame = performance.now();
      const state = {
        hasSvg: !!box.querySelector('svg'),
        spinner: !!box.querySelector('.spinner'),
        url: document.querySelector('#qrUrlCode').textContent,
        modalShown: document.querySelector('#qrModal').classList.contains('show'),
        qrPathLen: (box.querySelector('svg path') || { getAttribute: () => '' }).getAttribute('d').length,
        rect: (() => { const r = box.getBoundingClientRect(); return { w: Math.round(r.width), h: Math.round(r.height), visible: r.width > 50 && r.bottom > 0 && r.top < innerHeight }; })()
      };
      requestAnimationFrame(() => { resolve(Object.assign({ firstFrameMs: +(performance.now() - t0).toFixed(2) }, sync, state)); });
    });
  }))()`);
  runs.push(one);
  await sleep(60);
}
const stillCorrect = await evaluate(`(() => ({ hasSvg: !!document.querySelector('#qrBox svg'), url: document.querySelector('#qrUrlCode').textContent, modal: document.querySelector('#qrModal').classList.contains('show') }))()`);
// 截图（保持二维码弹窗打开，展示成品）
const h1 = await evaluate(`(() => { document.querySelector('#qrModal').classList.remove('show'); document.querySelector('#qrModal').setAttribute('aria-hidden','true'); document.body.classList.remove('modal-open'); window.scrollTo(0,0); return true; })()`);
await sleep(350);
const shot = await send('Page.captureScreenshot', { format: 'png' }, 20000);
fs.writeFileSync(outShot, Buffer.from(shot.data, 'base64'));
// 接口延迟
const lat = [];
for (let i = 0; i < 20; i++) { const t = performance.now(); await fetch('http://127.0.0.1:8654/api/info', { cache: 'no-store' }).then((r) => r.text()); lat.push(performance.now() - t); }
lat.sort((a, b) => a - b);
// 实测：打开二维码后模拟一台局域网手机 hello 上线，二维码弹窗应自动关闭
let autoClose = { tested: false };
try {
  const info = await (await fetch('http://127.0.0.1:8654/api/info')).json();
  const lan = (info.ips || []).find((ip) => !ip.startsWith('127.'));
  const opened = await evaluate(`(() => { document.querySelector('#qrOpen').click(); return { shown: document.querySelector('#qrModal').classList.contains('show'), hasSvg: !!document.querySelector('#qrBox svg') }; })()`);
  const phoneId = 'dauto' + Date.now().toString(16);
  const reg = await fetch(`http://${lan}:8654/api/hello`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: phoneId, name: '测试手机', kind: 'phone' }) }).then((r) => r.json());
  let after = null;
  for (let i = 0; i < 30; i++) {
    await sleep(100);
    after = await evaluate(`(() => ({ shown: document.querySelector('#qrModal').classList.contains('show'), hidden: document.querySelector('#qrModal').getAttribute('aria-hidden'), toasts: document.querySelector('#toasts').textContent, devices: [...document.querySelectorAll('#deviceList .dev-name')].map(e => e.textContent) }))()`);
    if (!after.shown) break;
  }
  autoClose = { tested: true, lan, phoneLocal: reg.local, opened, after, passed: opened.shown && opened.hasSvg && !after.shown && after.toasts.includes('二维码已自动关闭') };
} catch (e) { autoClose = { tested: true, error: String(e && e.message || e), passed: false }; }
const summary = {
  basic, runs, stillCorrect, errors,
  qrOpen: {
    domMsMax: Math.max(...runs.map((r) => r.domMs)),
    firstFrameMsAvg: +(runs.reduce((a, r) => a + r.firstFrameMs, 0) / runs.length).toFixed(2),
    firstFrameMsMax: Math.max(...runs.map((r) => r.firstFrameMs)),
    allHaveSvgSync: runs.every((r) => r.hasSvgNow && r.hasSvg && !r.spinnerNow && !r.spinner),
    url: runs[0].url, qrPathLen: runs[0].qrPathLen
  },
  apiInfoMs: { median: +lat[10].toFixed(2), max: +lat[19].toFixed(2) },
  autoClose,
  screenshot: outShot
};
console.log(JSON.stringify(summary, null, 1));
ws.close();
process.exit(errors.length || !autoClose.passed ? 2 : 0);
