#!/usr/bin/env node
/**
 * Bridge script for mail-otp-hub (162i.com EwoMail 8010 Admin + RainLoop 8000 Webmail).
 * Shares encrypted state files in ../mail-otp-hub/data/ (encryption.key, admin-session.enc, mailboxes.enc).
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PROGRAM_DIR = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.dirname(PROGRAM_DIR);
const HUB_DIR = path.join(ROOT, 'mail-otp-hub');
const DATA_DIR = path.join(HUB_DIR, 'data');

const MAIL_ADMIN = process.env.MAIL_ADMIN_URL || 'http://mail.162i.com:8010';
const DOMAIN = process.env.MAIL_DOMAIN || '162i.com';
const mailboxSettingsPath = path.join(ROOT, '配置资料', '邮箱服务.json');
const mailboxSettings = fs.existsSync(mailboxSettingsPath) ? JSON.parse(fs.readFileSync(mailboxSettingsPath, 'utf8').replace(/^\uFEFF/, '')) : {};
const MAILBOX_PASSWORD = process.env.MAILBOX_PASSWORD || mailboxSettings.default_mailbox_password || '';

fs.mkdirSync(DATA_DIR, { recursive: true, mode: 0o700 });

const keyPath = path.join(DATA_DIR, 'encryption.key');
const storePath = path.join(DATA_DIR, 'mailboxes.enc');
const adminSessionPath = path.join(DATA_DIR, 'admin-session.enc');
const captchaSessionPath = path.join(DATA_DIR, 'captcha-session.enc');

if (!fs.existsSync(keyPath)) {
  fs.writeFileSync(keyPath, crypto.randomBytes(32), { mode: 0o600 });
}
const encKey = fs.readFileSync(keyPath);

function writeEncryptedJson(filePath, value) {
  const iv = crypto.randomBytes(12);
  const cipher = crypto.createCipheriv('aes-256-gcm', encKey, iv);
  const body = Buffer.concat([cipher.update(JSON.stringify(value)), cipher.final()]);
  fs.writeFileSync(filePath, Buffer.concat([iv, cipher.getAuthTag(), body]), { mode: 0o600 });
}

function readEncryptedJson(filePath, fallback = null) {
  if (!fs.existsSync(filePath)) return fallback;
  try {
    const data = fs.readFileSync(filePath);
    const decipher = crypto.createDecipheriv('aes-256-gcm', encKey, data.subarray(0, 12));
    decipher.setAuthTag(data.subarray(12, 28));
    return JSON.parse(Buffer.concat([decipher.update(data.subarray(28)), decipher.final()]).toString('utf8'));
  } catch {
    return fallback;
  }
}

function readStore() {
  const res = readEncryptedJson(storePath, []);
  return Array.isArray(res) ? res : [];
}

function writeStore(items) {
  writeEncryptedJson(storePath, items);
}

function parseSetCookies(headers) {
  const raw = headers.getSetCookie?.() || (headers.get('set-cookie') ? [headers.get('set-cookie')] : []);
  const next = new Map();
  for (const cookie of raw) {
    const pair = cookie.split(';', 1)[0];
    const pos = pair.indexOf('=');
    if (pos > 0) next.set(pair.slice(0, pos), pair.slice(pos + 1));
  }
  return next;
}

function mergeCookies(target, headers) {
  for (const [k, v] of parseSetCookies(headers)) target.set(k, v);
}

function cookieHeader(cookies) {
  return [...cookies].map(([k, v]) => `${k}=${v}`).join('; ');
}

async function httpRequest(url, options = {}, cookies = new Map()) {
  const headers = new Headers(options.headers || {});
  const cookie = cookieHeader(cookies);
  if (cookie) headers.set('Cookie', cookie);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), options.timeoutMs || 12000);
  try {
    const response = await fetch(url, { ...options, headers, redirect: 'manual', signal: controller.signal });
    mergeCookies(cookies, response.headers);
    return response;
  } finally {
    clearTimeout(timeout);
  }
}

function loadAdminState() {
  const saved = readEncryptedJson(adminSessionPath, null);
  if (saved && Array.isArray(saved.cookies) && saved.cookies.length) {
    return {
      cookies: new Map(saved.cookies),
      username: String(saved.username || 'admin'),
      loggedIn: true,
    };
  }
  return { cookies: new Map(), username: '', loggedIn: false };
}

function saveAdminState(state) {
  if (!state.loggedIn || !state.cookies.size) {
    if (fs.existsSync(adminSessionPath)) fs.unlinkSync(adminSessionPath);
    return;
  }
  writeEncryptedJson(adminSessionPath, {
    username: state.username || 'admin',
    cookies: [...state.cookies],
    savedAt: Date.now(),
  });
}

async function verifyAdminSession(state) {
  if (!state.loggedIn || !state.cookies.size) {
    state.loggedIn = false;
    return false;
  }
  try {
    const resp = await httpRequest(`${MAIL_ADMIN}/Users`, { timeoutMs: 8000 }, state.cookies);
    const loc = resp.headers.get('location') || '';
    if (resp.status === 302 && /\/Index\/login/i.test(loc)) {
      state.loggedIn = false;
      state.cookies.clear();
      saveAdminState(state);
      return false;
    }
    if (resp.ok) {
      saveAdminState(state);
      return true;
    }
    return state.loggedIn;
  } catch {
    return state.loggedIn;
  }
}

function randomPrefix() {
  const alphabet = 'abcdefghijklmnopqrstuvwxyz0123456789';
  const length = crypto.randomInt(10, 15);
  const firstAlpha = 'abcdefghijklmnopqrstuvwxyz'[crypto.randomInt(26)];
  return firstAlpha + Array.from({ length: length - 1 }, () => alphabet[crypto.randomInt(alphabet.length)]).join('');
}

async function createSingleMailbox(adminState, prefix, name) {
  const email = `${prefix}@${DOMAIN}`;
  const password = MAILBOX_PASSWORD;
  if (!password) throw new Error('请先在邮箱配置中设置新建邮箱默认密码。');
  const form = new URLSearchParams({
    email,
    uname: name,
    tel: '',
    active: '1',
    password,
    password2: password,
    _method: 'put',
  });
  const response = await httpRequest(
    `${MAIL_ADMIN}/Users/edit`,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded',
        'X-Requested-With': 'XMLHttpRequest',
      },
      body: form.toString(),
      timeoutMs: 12000,
    },
    adminState.cookies
  );
  const text = await response.text();
  if (response.status === 302 && /\/Index\/login/i.test(response.headers.get('location') || '')) {
    adminState.loggedIn = false;
    adminState.cookies.clear();
    saveAdminState(adminState);
    const err = new Error('8010 管理后台登录会话已过期，请先重新登录 8010 后台。');
    err.code = 'ADMIN_SESSION_EXPIRED';
    throw err;
  }
  let data = null;
  try {
    data = JSON.parse(text);
  } catch {
    data = null;
  }
  if (!response.ok || Number(data?.status) !== 1) {
    throw new Error(data?.msg || `8010 后台未确认创建成功（HTTP ${response.status}）`);
  }
  saveAdminState(adminState);
  const item = {
    email,
    name,
    password,
    createdAt: new Date().toISOString(),
    latest: null,
    error: '',
  };
  const current = readStore();
  if (!current.some(x => x.email.toLowerCase() === email.toLowerCase())) {
    writeStore([...current, item]);
  }
  return item;
}

async function main() {
  const action = process.argv[2] || 'status';
  const rawArg = process.argv[3] || '{}';
  let payload = {};
  try {
    payload = JSON.parse(rawArg);
  } catch {
    payload = {};
  }

  if (action === 'status') {
    const adminState = loadAdminState();
    const valid = await verifyAdminSession(adminState);
    const mailboxes = readStore();
    console.log(
      JSON.stringify({
        ok: true,
        domain: DOMAIN,
        defaultPassword: MAILBOX_PASSWORD,
        adminUrl: MAIL_ADMIN,
        adminLoggedIn: valid,
        adminUsername: valid ? adminState.username : '',
        mailboxes: mailboxes.map(m => ({
          email: m.email,
          password: m.password || MAILBOX_PASSWORD,
          name: m.name || '验证码邮箱',
          createdAt: m.createdAt || '',
          latest: m.latest || null,
        })),
      })
    );
    return;
  }

  if (action === 'captcha') {
    const cookies = new Map();
    await httpRequest(`${MAIL_ADMIN}/Index/login`, { timeoutMs: 10000 }, cookies);
    const cap = await httpRequest(`${MAIL_ADMIN}/Index/captcha?${Date.now()}`, { timeoutMs: 10000 }, cookies);
    if (!cap.ok) {
      throw new Error(`验证码图片请求失败（HTTP ${cap.status}）`);
    }
    writeEncryptedJson(captchaSessionPath, {
      cookies: [...cookies],
      savedAt: Date.now(),
    });
    const contentType = cap.headers.get('content-type') || 'image/jpeg';
    const base64 = Buffer.from(await cap.arrayBuffer()).toString('base64');
    const dataUrl = `data:${contentType};base64,${base64}`;
    console.log(
      JSON.stringify({
        ok: true,
        image: dataUrl,
        imageDataUrl: dataUrl,
      })
    );
    return;
  }

  if (action === 'login') {
    const username = String(payload.username || '').trim();
    const password = String(payload.password || '');
    const captcha = String(payload.captcha || payload.captchaCode || '').trim();
    if (!username || !password || !captcha) {
      throw new Error('请填写 8010 管理员账号、密码和图形验证码。');
    }
    const savedCap = readEncryptedJson(captchaSessionPath, null);
    const cookies = savedCap && Array.isArray(savedCap.cookies) ? new Map(savedCap.cookies) : new Map();
    const form = new URLSearchParams({ username, password, captcha, _method: 'put' });
    const response = await httpRequest(
      `${MAIL_ADMIN}/Index/login`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/x-www-form-urlencoded',
          'X-Requested-With': 'XMLHttpRequest',
        },
        body: form.toString(),
        timeoutMs: 12000,
      },
      cookies
    );
    const data = await response.json();
    if (Number(data.status) !== 1) {
      throw new Error(data.msg || '8010 管理后台登录失败，请刷新验证码后重试。');
    }
    const adminState = {
      cookies,
      username,
      loggedIn: true,
    };
    saveAdminState(adminState);
    console.log(
      JSON.stringify({
        ok: true,
        adminLoggedIn: true,
        adminUsername: username,
      })
    );
    return;
  }

  if (action === 'create_random') {
    const adminState = loadAdminState();
    const isOnline = await verifyAdminSession(adminState);
    if (!isOnline) {
      const err = new Error('8010 管理后台会话未连接或已过期，请先登录 8010 管理后台。');
      err.code = 'ADMIN_SESSION_EXPIRED';
      throw err;
    }
    const count = Number(payload.count || 1);
    if (!Number.isInteger(count) || count < 1 || count > 100) {
      throw new Error('单次生成邮箱数量需为 1～100 的整数。');
    }
    const name = String(payload.name || 'Facebook注册邮箱').trim().slice(0, 60);
    const existingStore = readStore();
    const reserved = new Set(existingStore.map(x => String(x.email || '').toLowerCase().split('@')[0]));
    if (Array.isArray(payload.excludeEmails)) {
      for (const em of payload.excludeEmails) {
        reserved.add(String(em || '').toLowerCase().split('@')[0]);
      }
    }

    const prefixes = [];
    while (prefixes.length < count) {
      const p = randomPrefix();
      if (!reserved.has(p)) {
        reserved.add(p);
        prefixes.push(p);
      }
    }

    const created = [];
    const failed = [];
    for (let i = 0; i < prefixes.length; i++) {
      const prefix = prefixes[i];
      try {
        const item = await createSingleMailbox(adminState, prefix, name);
        created.push({
          email: item.email,
          password: item.password || MAILBOX_PASSWORD,
          createdAt: item.createdAt,
        });
      } catch (e) {
        failed.push({ email: `${prefix}@${DOMAIN}`, error: e.message });
        if (e.code === 'ADMIN_SESSION_EXPIRED') {
          break;
        }
      }
    }

    console.log(
      JSON.stringify({
        ok: true,
        domain: DOMAIN,
        password: MAILBOX_PASSWORD,
        created,
        failed,
        totalInHub: readStore().length,
      })
    );
    return;
  }

  throw new Error(`未知的操作指令：${action}`);
}

main().catch(err => {
  console.log(
    JSON.stringify({
      ok: false,
      code: err.code || 'ERROR',
      error: err.message || String(err),
    })
  );
  process.exit(1);
});
