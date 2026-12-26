/*
 * 啾快传 · 局域网不限速快传 —— Windows 独立桌面端（Electron）
 *
 * 启动流程：
 *   1. 单实例锁：重复打开时只唤起已有窗口。
 *   2. 选择端口：默认 8654；被占用时复用已运行的啾快传后端，或自动换下一个空闲端口。
 *   3. 以无窗口方式启动内置后端（jiufast-core.exe，PyInstaller onedir，毫秒级启动）。
 *   4. 后端就绪后在独立应用窗口中打开界面：没有浏览器地址栏 / 标签页，也没有黑色控制台窗口。
 *   5. 关闭应用时自动结束后端进程；收到的文件默认存到「文档\啾快传收件箱」。
 */
const { app, BrowserWindow, Menu, dialog, shell } = require('electron');
const { spawn, spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');
const http = require('http');
const net = require('net');

const DEFAULT_PORT = 8654;
const LS_APP_NAME = '啾快传';
const gotLock = app.requestSingleInstanceLock();

let mainWindow = null;
let backendProc = null;
let backendPort = 0;
let backendOwned = false;
let backendExitInfo = null;
let backendReady = false;
let quitting = false;
let logFile = '';
const recentLogs = [];

function resPath(...parts) {
  return app.isPackaged ? path.join(process.resourcesPath, ...parts) : path.join(__dirname, ...parts);
}

function appendLog(chunk) {
  const text = String(chunk || '');
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    recentLogs.push(line);
    if (recentLogs.length > 160) recentLogs.shift();
  }
  if (logFile) {
    try { fs.appendFileSync(logFile, text); } catch (e) {}
  }
}

function probeBackend(port, timeoutMs) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (value) => { if (!done) { done = true; resolve(value); } };
    let req;
    try {
      req = http.get({ host: '127.0.0.1', port, path: '/api/info', timeout: timeoutMs || 700 }, (res) => {
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (d) => { body += d; if (body.length > 100000) req.destroy(); });
        res.on('end', () => {
          try {
            const data = JSON.parse(body);
            finish(res.statusCode === 200 && data && data.name === 'JiuFast' ? data : null);
          } catch (e) { finish(null); }
        });
      });
      req.on('timeout', () => { req.destroy(); finish(null); });
      req.on('error', () => finish(null));
    } catch (e) { finish(null); }
  });
}

function isPortFree(port) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.once('error', () => resolve(false));
    srv.once('listening', () => { srv.close(() => resolve(true)); });
    try { srv.listen({ port, host: '0.0.0.0', exclusive: true }); } catch (e) { resolve(false); }
  });
}

async function choosePort() {
  if (await probeBackend(DEFAULT_PORT, 600)) return { port: DEFAULT_PORT, reuse: true };
  if (await isPortFree(DEFAULT_PORT)) return { port: DEFAULT_PORT, reuse: false };
  for (let p = DEFAULT_PORT + 1; p <= DEFAULT_PORT + 20; p++) {
    if (await probeBackend(p, 350)) return { port: p, reuse: true };
    if (await isPortFree(p)) return { port: p, reuse: false };
  }
  throw new Error('端口 8654–8674 均被占用，无法启动本地服务。');
}

function inboxDirectory() {
  if (process.env.JIUFAST_INBOX_DIR) return process.env.JIUFAST_INBOX_DIR;
  return path.join(app.getPath('documents'), '啾快传收件箱');
}

function startBackend(port) {
  const core = resPath('backend', process.platform === 'win32' ? 'jiufast-core.exe' : 'jiufast-core');
  if (!fs.existsSync(core)) throw new Error('找不到内置快传核心：' + core);
  const inbox = inboxDirectory();
  const args = ['--no-open', '--port', String(port), '--dir', inbox];
  backendExitInfo = null;
  backendReady = false;
  appendLog('\n[' + new Date().toISOString() + '] 启动后端 ' + core + ' ' + args.join(' ') + '\n');
  const child = spawn(core, args, {
    cwd: path.dirname(core),
    windowsHide: true,            // 关键：不显示控制台窗口
    stdio: ['ignore', 'pipe', 'pipe'],
    env: Object.assign({}, process.env, { PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' })
  });
  backendProc = child;
  backendOwned = true;
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', appendLog);
  child.stderr.on('data', appendLog);
  child.on('error', (err) => {
    backendExitInfo = { code: -1, error: String(err && err.message || err) };
    appendLog('后端启动错误：' + backendExitInfo.error);
  });
  child.on('exit', (code, signal) => {
    backendExitInfo = { code, signal };
    appendLog('后端进程退出：code=' + code + ' signal=' + signal);
    if (backendProc === child) backendProc = null;
    if (!quitting && backendReady) {
      dialog.showErrorBox(LS_APP_NAME + ' 服务已停止', '内置快传服务意外退出（代码 ' + code + '）。\n请重新启动应用。');
      app.quit();
    }
  });
}

async function waitBackendReady(port, timeoutMs) {
  const deadline = Date.now() + (timeoutMs || 20000);
  while (Date.now() < deadline) {
    if (backendExitInfo) throw new Error('内置服务启动失败（退出码 ' + backendExitInfo.code + (backendExitInfo.error ? '：' + backendExitInfo.error : '') + '）。\n\n' + recentLogs.slice(-8).join('\n'));
    const info = await probeBackend(port, 500);
    if (info) return info;
    await new Promise((r) => setTimeout(r, 110));
  }
  throw new Error('等待内置服务启动超时。\n\n' + recentLogs.slice(-8).join('\n'));
}

function stopBackend() {
  const child = backendProc;
  backendProc = null;
  if (!child || !backendOwned) return;
  backendOwned = false;
  try {
    if (child.exitCode !== null) return;
    if (process.platform === 'win32') {
      // PyInstaller 引导进程会再派生实际服务进程，按进程树一起结束，避免残留后台
      spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
    } else {
      child.kill('SIGTERM');
    }
  } catch (e) {}
}

function createWindow(port) {
  const iconPath = resPath('assets', process.platform === 'win32' ? 'icon.ico' : 'icon.png');
  const baseUrl = 'http://127.0.0.1:' + port;
  const win = new BrowserWindow({
    width: 1280,
    height: 880,
    minWidth: 960,
    minHeight: 640,
    show: false,
    title: '啾快传 · 局域网不限速快传',
    backgroundColor: '#eef3fb',
    icon: fs.existsSync(iconPath) ? iconPath : undefined,
    autoHideMenuBar: true,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false
    }
  });
  mainWindow = win;
  win.setMenuBarVisibility(false);

  let shown = false;
  const showWindow = () => {
    if (shown || win.isDestroyed()) return;
    shown = true;
    win.show();
    win.focus();
  };
  win.once('ready-to-show', showWindow);
  const fallbackShow = setTimeout(showWindow, 3500);
  win.on('closed', () => { clearTimeout(fallbackShow); if (mainWindow === win) mainWindow = null; });

  win.webContents.on('will-navigate', (event, url) => {
    if (url.startsWith(baseUrl + '/')) return;
    event.preventDefault();
    if (/^https?:\/\//i.test(url)) shell.openExternal(url);
  });

  // 收件箱的「预览」会在独立子窗口中打开；其它外部链接交给系统浏览器
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith(baseUrl + '/api/download/')) {
      return {
        action: 'allow',
        overrideBrowserWindowOptions: {
          width: 1100,
          height: 800,
          minWidth: 640,
          minHeight: 480,
          autoHideMenuBar: true,
          backgroundColor: '#0b1220',
          icon: fs.existsSync(iconPath) ? iconPath : undefined,
          webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true }
        }
      };
    }
    if (/^https?:\/\//i.test(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.on('did-create-window', (child) => {
    try { child.setMenuBarVisibility(false); } catch (e) {}
  });

  win.loadURL(baseUrl + '/');
}

async function boot() {
  try {
    Menu.setApplicationMenu(null);
    logFile = path.join(app.getPath('userData'), 'backend.log');
    try { fs.mkdirSync(path.dirname(logFile), { recursive: true }); fs.writeFileSync(logFile, ''); } catch (e) {}
    const chosen = await choosePort();
    backendPort = chosen.port;
    if (chosen.reuse) {
      backendReady = true;
      backendOwned = false;
      appendLog('复用已运行的啾快传后端，端口 ' + chosen.port + '\n');
    } else {
      startBackend(chosen.port);
      await waitBackendReady(chosen.port, 20000);
      backendReady = true;
    }
    createWindow(chosen.port);
  } catch (err) {
    try { stopBackend(); } catch (e) {}
    dialog.showErrorBox(LS_APP_NAME + ' 启动失败', String(err && err.message || err) + (logFile ? '\n\n日志：' + logFile : ''));
    app.quit();
  }
}

if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    }
  });
  app.whenReady().then(boot);
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0 && backendPort) createWindow(backendPort);
  });
  app.on('window-all-closed', () => { app.quit(); });
  app.on('before-quit', () => { quitting = true; stopBackend(); });
  process.on('exit', () => { try { stopBackend(); } catch (e) {} });
}
