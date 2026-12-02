import { isIP } from 'node:net';
import { execFile } from 'node:child_process';
import { setTimeout as delay } from 'node:timers/promises';
import { promisify } from 'node:util';
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdtemp, open, readFile, rm, stat } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { chromium } from 'playwright';
import { Server as ProxyServer } from 'proxy-chain';
import { isAbsolute, join } from 'node:path';

export const fingerprintOverrides = {
  screenWidth: { flag: 'screen-width', min: 800, max: 7680 },
  screenHeight: { flag: 'screen-height', min: 600, max: 4320 },
  cpu: { flag: 'hardware-concurrency', min: 1, max: 64 },
  memory: { flag: 'device-memory', choices: [0.25, 0.5, 1, 2, 4, 8] },
};
export const fingerprintModes = {
  webrtc: ['auto', 'replace', 'direct', 'block'],
  location: ['ask', 'allow', 'block'],
  graphics: ['auto', 'software'],
  webgpu: ['auto', 'off'],
  noise: ['off', 'on'],
};
export const fingerprintLocales = ['en-US', 'en-GB'];

export function fingerprintOptions(values = {}) {
  return Object.fromEntries(Object.entries(fingerprintModes).map(([key, choices]) => [key, choices.includes(values[key]) ? values[key] : choices[0]]));
}

export async function applyFingerprintPermissions(context, config) {
  if (!config) return;
  const { geolocation, options } = config;
  if (geolocation) await context.setGeolocation(geolocation);
  const origins = ['https://www.instagram.com', 'https://www.facebook.com'];
  if (options.location === 'allow' && geolocation) {
    for (const origin of origins) await context.grantPermissions(['geolocation'], { origin });
  } else if (options.location === 'block') {
    const page = context.pages()[0] || await context.newPage();
    const cdp = await context.newCDPSession(page);
    try {
      const { targetInfo } = await cdp.send('Target.getTargetInfo');
      for (const origin of origins) {
        await cdp.send('Browser.setPermission', {
          permission: { name: 'geolocation' }, setting: 'denied', origin,
          browserContextId: targetInfo.browserContextId,
        });
      }
      // Chromium clears these permission overrides when the CDP session detaches.
    } catch (error) {
      await cdp.detach().catch(() => {});
      throw error;
    }
  }
}

export const fingerprintSeed = (value) => createHash('sha256').update(value).digest().readUInt32BE();
export const supportsFingerprintPlatform = (platform, host = process.platform) => host !== 'win32' || platform !== 'macos';
export const macosFingerprintUnavailable = 'Windows 版暂时停用 macOS 指纹。请在指纹配置中将该环境切换为 Windows 或 Linux，再打开环境。';
export function fingerprintContextOptions(browser, viewport, { headless, proxy, direct, manual = false }) {
  const screen = browser.screen || viewport;
  return {
    ...browser.launch,
    headless,
    locale: browser.config?.locale || 'en-US',
    ...(headless ? {
      viewport: { width: Math.min(viewport.width, screen.width), height: Math.min(viewport.height, screen.height) },
      screen,
    } : { viewport: null }),
    proxy,
    args: [
      ...browser.args,
      '--disable-notifications',
      ...(direct ? ['--no-proxy-server'] : []),
      ...(!headless && !manual && process.platform === 'win32' ? ['--window-position=-32000,-32000'] : []),
    ],
  };
}

export async function centerManualBrowserWindow(page) {
  const session = await page.context().newCDPSession(page);
  try {
    const target = await session.send('Browser.getWindowForTarget');
    const { windowId } = target;
    let bounds = target.bounds;
    if (bounds.windowState === 'minimized') {
      await session.send('Browser.setWindowBounds', { windowId, bounds: { windowState: 'normal' } });
      // Native window restoration can finish after the CDP command returns.
      for (let attempt = 0; attempt < 40; attempt++) {
        bounds = (await session.send('Browser.getWindowBounds', { windowId })).bounds;
        if (bounds.windowState !== 'minimized') break;
        await delay(50);
      }
    }
    if (bounds.windowState !== 'normal') return;
    const { frameTree } = await session.send('Page.getFrameTree');
    const { executionContextId } = await session.send('Page.createIsolatedWorld', { frameId: frameTree.frame.id });
    const { result: { value: area } } = await session.send('Runtime.evaluate', {
      // Read the native display rather than a screen value modified by page scripts.
      expression: '({ left: screen.availLeft, top: screen.availTop, width: screen.availWidth, height: screen.availHeight })',
      contextId: executionContextId,
      returnByValue: true,
    });
    if (!area || ![area.left, area.top, area.width, area.height, bounds.width, bounds.height].every(Number.isFinite)) return;
    const width = Math.min(bounds.width, area.width);
    const height = Math.min(bounds.height, area.height);
    if (width <= 0 || height <= 0) return;
    await session.send('Browser.setWindowBounds', { windowId, bounds: {
      left: Math.round(area.left + (area.width - width) / 2),
      top: Math.round(area.top + (area.height - height) / 2),
      width,
      height,
    } });
  } finally {
    await session.detach().catch(() => {});
  }
}

export function fingerprintProxyRelay(proxy) {
  if (!proxy?.server.startsWith('socks5://') || !proxy.username) return;
  const upstream = new URL(proxy.server);
  upstream.protocol = 'socks5h:';
  upstream.username = encodeURIComponent(proxy.username);
  upstream.password = encodeURIComponent(proxy.password || '');
  return new ProxyServer({
    host: '127.0.0.1',
    port: 0,
    prepareRequestFunction: () => ({ upstreamProxyUrl: upstream.href }),
  });
}
export async function readFingerprint(root, account) {
  const config = await readFile(join(root, 'fingerprint.json'), 'utf8').then(JSON.parse).catch((error) => {
    if (error.code !== 'ENOENT') throw error;
    return {};
  });
  return { platform: config.platform || ({ darwin: 'macos', win32: 'windows', linux: 'linux' }[process.platform]),
    seed: config.seed ?? fingerprintSeed(account), timezone: config.timezone || '', ip: config.ip || '',
    locale: fingerprintLocales.includes(config.locale) ? config.locale : fingerprintLocales[0],
    options: fingerprintOptions(config.options), geolocation: config.geolocation || null, overrides: config.overrides || {} };
}

export function accountBrowserTarget(root, metadata = {}) {
  const apostate = join(root, 'browser-apostate');
  // Legacy accounts keep their existing Apostate profile if one is already present.
  const browserType = metadata.browserType ?? (existsSync(apostate) ? 'apostate' : 'chromium');
  if (browserType !== 'chromium' && browserType !== 'apostate') {
    throw Object.assign(Error('账号保存的浏览器类型无效，请检查账号环境配置。'), { code: 'BROWSER_ENVIRONMENT' });
  }
  return { browserType, directory: browserType === 'apostate' ? apostate : join(root, 'browser') };
}

async function cachedMacApostate(directory) {
  if (process.platform !== 'darwin' || process.arch !== 'arm64') return;
  const version = await readFile(join(directory, 'Last Version'), 'utf8').catch((error) => {
    if (error.code !== 'ENOENT') throw error;
  });
  const savedVersion = version?.trim();
  if (!/^\d+\.\d+\.\d+\.\d+$/.test(savedVersion || '')) return;
  const cache = process.env.APOSTATE_CACHE_DIR || join(homedir(), 'Library', 'Caches', 'apostate');
  return join(cache, savedVersion, 'macos-arm64', 'install', 'Chromium.app', 'Contents', 'MacOS', 'Chromium');
}

export async function accountBrowser(root, account, { metadata, nativeChrome = false, manual = false } = {}) {
  metadata ??= await readFile(join(root, 'account-meta.json'), 'utf8').then(JSON.parse).catch((error) => {
    if (error.code !== 'ENOENT') throw error;
    return {};
  });
  const { browserType, directory } = accountBrowserTarget(root, metadata);
  if (browserType === 'chromium') return {
    directory,
    launch: !nativeChrome && process.env.POSTER_CHROMIUM
      ? { executablePath: process.env.POSTER_CHROMIUM } : { channel: 'chrome' },
    args: [],
  };
  const executable = process.env.POSTER_APOSTATE_PATH || await cachedMacApostate(directory);
  if (!executable || !(await stat(executable).catch((error) => {
    if (error.code !== 'ENOENT') throw error;
  }))?.isFile()) {
    throw Object.assign(Error('该账号使用 Apostate，请配置有效的 POSTER_APOSTATE_PATH 后重试。'), { code: 'BROWSER_ENVIRONMENT' });
  }
  const config = await readFingerprint(root, account);
  if (!supportsFingerprintPlatform(config.platform)) {
    throw Object.assign(Error(macosFingerprintUnavailable), { code: 'BROWSER_ENVIRONMENT' });
  }

  const options = apostateBrowserOptions(config, executable);
  const extension = manual ? process.env.POSTER_COOKIE_EDITOR_PATH : undefined;
  if (extension && isAbsolute(extension) && !extension.includes(',') &&
      (await stat(join(extension, 'manifest.json')).catch(() => null))?.isFile()) {
    options.launch.ignoreDefaultArgs = ['--disable-extensions'];
    options.args.push('--disable-extensions-except=' + extension, '--load-extension=' + extension);
  }
  return { directory, ...options };
}

function apostateBrowserOptions(config, executablePath) {
  const { screenWidth, screenHeight } = config.overrides;
  return { config, launch: { executablePath },
    screen: screenWidth && screenHeight ? { width: screenWidth, height: screenHeight } : undefined,
    args: fingerprintArgs(config) };
}

function fingerprintArgs({ seed, platform, timezone, locale = 'en-US', overrides = {}, options = fingerprintOptions(), ip }) {
  return ['--fingerprint=' + seed, '--fingerprint-locale=' + locale,
    ...(platform ? ['--fingerprint-platform=' + platform] : []),
    ...(timezone ? ['--fingerprint-timezone=' + timezone] : []),
    ...(options.webrtc === 'replace' && isIP(ip || '') ? ['--fingerprint-webrtc-ip=' + ip, '--fingerprint-webrtc-udp=block'] : []),
    ...(['direct', 'block'].includes(options.webrtc) ? ['--fingerprint-webrtc-udp=' + options.webrtc] : []),
    ...(options.noise === 'on' ? ['--fingerprint-noise'] : []),
    ...(options.graphics === 'software' ? ['--disable-gpu'] : []),
    ...(options.webgpu === 'off' ? ['--disable-features=WebGPU,WebGPUService'] : []),
    ...Object.entries(fingerprintOverrides).flatMap(([key, { flag }]) =>
      overrides[key] == null ? [] : ['--fingerprint-' + flag + '=' + overrides[key]])];
}

const explain = promisify(execFile);
export async function describeFingerprint(config) {
  const executable = process.env.POSTER_APOSTATE_PATH;
  if (!executable) throw Error('需要启用 Apostate 才能读取指纹概要。');
  const { stdout } = await explain(executable, [...fingerprintArgs(config), '--fingerprint-explain'],
    { timeout: 6000, maxBuffer: 256 * 1024, windowsHide: true });
  const version = stdout.match(/^  chromium\s+(\S+)/m)?.[1];
  if (!version) throw Error('当前浏览器未返回指纹概要。');
  const surfaces = {};
  for (const [, field, layer, value] of stdout.matchAll(/^(\S+) {2,}(\S+) {2,}\S+ {2,}(.+)$/gm)) {
    if (field === 'surface') continue;
    surfaces[field] = layer === 'host-inherited' ? '跟随本机' : value;
  }
  return { version, surfaces, timezone: config.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone };
}

export async function measureFingerprint(config, viewport, { headless = true, proxy, direct = false } = {}) {
  const executablePath = process.env.POSTER_APOSTATE_PATH;
  if (!executablePath) throw Error('需要启用 Apostate 才能检测指纹。');
  if (!supportsFingerprintPlatform(config.platform)) throw Error(macosFingerprintUnavailable);
  const directory = await mkdtemp(join(tmpdir(), 'poster-fingerprint-'));
  let context;
  let relay;
  try {
    const browser = apostateBrowserOptions(config, executablePath);
    relay = fingerprintProxyRelay(proxy);
    await relay?.listen();
    context = await chromium.launchPersistentContext(directory, {
      ...fingerprintContextOptions(browser, viewport, { headless, direct, proxy: relay ? { server: 'http://127.0.0.1:' + relay.port } : proxy }),
      timeout: 15000,
      serviceWorkers: 'block',
    });
    await applyFingerprintPermissions(context, config);
    const page = context.pages()[0] || await context.newPage();
    await context.route('**/*', (route) => route.fulfill({ contentType: 'text/html', body: '<!doctype html>' }));
    await page.goto('https://fingerprint.invalid/', { timeout: 5000 });
    const actual = await page.evaluate(async () => {
      const gl = document.createElement('canvas').getContext('webgl');
      const debug = gl?.getExtension('WEBGL_debug_renderer_info');
      const adapter = await Promise.race([
        navigator.gpu?.requestAdapter().catch(() => null),
        new Promise((resolve) => setTimeout(resolve, 1500)),
      ]);
      return {
        ua: navigator.userAgent, languages: navigator.languages.join(', '),
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        screen: screen.width + ' × ' + screen.height,
        viewport: innerWidth + ' × ' + innerHeight,
        webrtcAvailable: typeof RTCPeerConnection === 'function',
        cpu: navigator.hardwareConcurrency,
        memory: navigator.deviceMemory,
        webgl: debug ? [gl.getParameter(debug.UNMASKED_VENDOR_WEBGL), gl.getParameter(debug.UNMASKED_RENDERER_WEBGL)].join(' / ') : null,
        webgpu: adapter ? [adapter.info.vendor, adapter.info.architecture, adapter.info.description].filter(Boolean).join(' / ') : null,
        dnt: navigator.doNotTrack,
      };
    });
    const locationPermissions = {};
    for (const [platform, origin] of Object.entries({ instagram: 'https://www.instagram.com/', facebook: 'https://www.facebook.com/' })) {
      await page.goto(origin, { timeout: 5000 });
      locationPermissions[platform] = await page.evaluate(async () => (await navigator.permissions.query({ name: 'geolocation' })).state);
    }
    return { ...actual, engine: 'Apostate', headless, locationPermissions };
  } finally {
    await context?.close().catch(() => {});
    await relay?.close(true).catch(() => {});
    await rm(directory, { recursive: true, force: true });
  }
}

export async function mergeProfileCookies(root, account, platform, entries) {
  const domain = platform === 'instagram' ? 'instagram.com' : 'facebook.com';
  if (!Array.isArray(entries) || !entries.length || entries.length > 200) throw Error('请选择含 1–200 条 Cookie 的 JSON 文件。');
  const cookies = entries.map((entry) => {
    const host = typeof entry?.domain === 'string' ? entry.domain.toLowerCase() : '';
    const clean = host.replace(/^\./, '');
    if ((clean !== domain && !clean.endsWith('.' + domain)) || !/^[.a-z0-9-]+$/.test(host) ||
        typeof entry.name !== 'string' || !entry.name || typeof entry.value !== 'string' ||
        typeof entry.path !== 'string' || !entry.path.startsWith('/')) throw Error('Cookie 格式或站点与所选平台不符。');
    const sameSite = { strict: 'Strict', lax: 'Lax', none: 'None', no_restriction: 'None' }[String(entry.sameSite).toLowerCase()];
    const expires = entry.expirationDate ?? entry.expires;
    return { name: entry.name, value: entry.value, domain: host, path: entry.path,
      secure: !!entry.secure, httpOnly: !!entry.httpOnly,
      ...(sameSite ? { sameSite } : {}),
      ...(!entry.session && Number.isFinite(expires) && expires > 0 ? { expires } : {}) };
  });
  const lock = join(root, 'publish.lock');
  const handle = await open(lock, 'wx', 0o600).catch((error) => {
    if (error.code === 'EEXIST') throw Error('请关闭账号环境后再合并 Cookie。');
    throw error;
  });
  let context;
  try {
    await handle.writeFile(String(process.pid));
    const browser = await accountBrowser(root, account);
    context = await chromium.launchPersistentContext(browser.directory, {
      ...browser.launch, headless: true, timeout: 15000, args: [...browser.args, '--proxy-server=http://127.0.0.1:1', '--proxy-bypass-list=<-loopback>'],
    });
    await context.addCookies(cookies).catch(() => { throw Error('浏览器拒绝导入，请检查 Cookie 格式和安全属性。'); });
    return cookies.length;
  } finally {
    try { await context?.close(); }
    finally {
      await handle.close();
      await rm(lock, { force: true });
    }
  }
}
