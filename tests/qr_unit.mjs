// 从 web/index.html 中提取真实的二维码生成器代码，在 Node 里运行并输出矩阵供 Python + OpenCV 解码验证
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const outFile = process.argv[2] || path.join(here, '..', '..', 'data', 'tmp', 'qr_cases.json');
const html = fs.readFileSync(path.join(here, '..', 'web', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const start = script.indexOf('const S = function');
const endMark = 'window.JiuFastQR = QR;';
const end = script.indexOf(endMark) + endMark.length;
if (start < 0 || end < endMark.length) throw new Error('无法定位二维码代码块');
const code = script.slice(start, end) + '\nreturn window.JiuFastQR;';
const QR = new Function('window', code)({});

const texts = [];
texts.push('http://a.cn/');                 // v1
texts.push('http://192.168.1.5:8654/');      // v2
texts.push('http://172.20.10.9:8654/?pin=123456'); // v3
const prefix = 'http://10.0.0.1:8654/';      // 21 字节
const ns = [0, 3, 5, 8, 15, 21, 22, 30, 41, 42, 50, 63, 64, 75, 85, 86, 95, 101, 102,
            115, 131, 132, 145, 159, 160, 175, 190, 192];
for (const n of ns) texts.push(prefix + 'x'.repeat(n));

const cases = [];
const versions = new Set();
for (const text of texts) {
  try {
    const r = QR.encode(text);
    versions.add(r.version);
    cases.push({
      text,
      bytes: new TextEncoder().encode(text).length,
      version: r.version,
      mask: r.mask,
      size: r.size,
      rows: r.mods ? r.mods.map((row) => Array.from(row).join('')) : r.modules.map((row) => Array.from(row).join(''))
    });
  } catch (e) {
    cases.push({ text, error: String(e) });
  }
}
// 超长内容应明确报错而不是产出坏码（v10-M 的 Byte 模式上限 213 字节）
let tooLong = null;
try { QR.encode('x'.repeat(214)); } catch (e) { tooLong = String(e); }
fs.writeFileSync(outFile, JSON.stringify({ cases, versions: Array.from(versions).sort((a, b) => a - b), tooLong }, null, 1), 'utf8');
console.log('cases', cases.length, 'versions', Array.from(versions).sort((a, b) => a - b).join(','), 'tooLong', tooLong);
