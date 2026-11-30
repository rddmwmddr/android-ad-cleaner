/* 桌面版启动兜底：窗口桥轮询、超时错误面板、迟到恢复与全局错误出口（#1495）。 */
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const { JSDOM, VirtualConsole } = require("jsdom");
const { openPage, pollResult } = require("./page.js");

const PAGE = path.resolve(__dirname, "../../gui/web/index.html");
const HTML = fs.readFileSync(PAGE, "utf8");
const EPOCH = 1_700_000_000_000;
const CUSTOM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) EdgeWebView/156.0";

const flush = async (turns = 4) => {
  for (let i = 0; i < turns; i++) await new Promise(resolve => setTimeout(resolve, 0));
};

function makeApi(over = {}) {
  const defaults = {
    env: () => ({ version: "0.4.5", adb: false }),
    adb_info: () => ({ path: null, source: "none" }),
    check_update: () => ({ state: "current", busy: false }),
    update_state: () => ({ state: "current", busy: false }),
    old_install_notice: () => ({}),
    dismiss_old_install: () => true,
  };
  const all = { ...defaults, ...over };
  return new Proxy({}, {
    get: (_, name) => typeof name === "string" && name in all
      ? (...args) => Promise.resolve().then(() => typeof all[name] === "function" ? all[name](...args) : all[name])
      : undefined,
  });
}

function mountRaw({ query = "?v=0.4.5", userAgent = CUSTOM_UA, beforeParse } = {}) {
  let now = EPOCH;
  let nextId = 1;
  const intervals = new Map();
  const jsdomErrors = [];
  const vc = new VirtualConsole();
  vc.on("jsdomError", err => jsdomErrors.push(err));

  const dom = new JSDOM(HTML, {
    url: "file://" + PAGE + query,
    runScripts: "dangerously",
    virtualConsole: vc,
    beforeParse(window) {
      Object.defineProperty(window.navigator, "userAgent", { value: userAgent, configurable: true });
      window.Date.now = () => now;
      window.setInterval = (fn, ms) => {
        const id = nextId++;
        intervals.set(id, { fn, ms, next: now + ms });
        return id;
      };
      window.clearInterval = id => { intervals.delete(id); };
      if (beforeParse) beforeParse(window);
    },
  });

  function advance(ms) {
    const target = now + ms;
    while (true) {
      let earliest = null;
      for (const [id, item] of intervals) {
        if (item.next <= target && (!earliest || item.next < earliest.next)) {
          earliest = { id, ...item };
        }
      }
      if (!earliest) break;
      now = earliest.next;
      const live = intervals.get(earliest.id);
      if (live) {
        live.next = now + live.ms;
        live.fn();
      }
    }
    now = target;
  }

  return {
    window: dom.window,
    document: dom.window.document,
    intervals,
    jsdomErrors,
    advance,
    close: () => dom.window.close(),
  };
}

test("轮询间隔与超时阈值由具名常量固定（#1495）", () => {
  const page = mountRaw();
  try {
    assert.equal(page.window.eval("BRIDGE_POLL_MS"), 100);
    assert.equal(page.window.eval("BRIDGE_TIMEOUT_MS"), 5000);
  } finally { page.close(); }
});

test("正常路径：桥未就绪前禁用侧栏按钮，就绪后真正清除轮询句柄并解锁连接页（#1495）", async () => {
  const page = mountRaw();
  try {
    const bootTimerId = page.window.eval("bootTimer");
    assert.equal(page.intervals.has(bootTimerId), true, "初始应当注册了真实轮询句柄");
    const sideBtns = [...page.document.querySelectorAll(".side-foot button")];
    assert.equal(sideBtns.every(b => b.disabled), true, "桥未就绪前侧栏按钮应当禁用防误触");

    page.window.pywebview = { api: makeApi({ env: () => ({ version: "0.4.5", adb: false }) }) };
    page.window.dispatchEvent(new page.window.Event("pywebviewready"));
    await flush();

    assert.equal(page.intervals.has(bootTimerId), false, "clearInterval 必须清除真正创建的 bootTimer 句柄");
    assert.equal(sideBtns.every(b => !b.disabled), true, "初始化完成后侧栏按钮解锁");
    assert.equal(page.document.querySelector("#ver").textContent, "版本 0.4.5");
    assert.equal(page.document.querySelector("#main h1").textContent, "连接手机");
    assert.equal(page.document.querySelector("#boot-error"), null);
  } finally { page.close(); }
});

test("pywebview 先注入空壳 api:{}、稍后挂方法时不抢跑报错，也不依赖事件只来一次（#1495）", async () => {
  let envCalls = 0;
  const page = mountRaw({
    beforeParse(window) {
      window.pywebview = { api: {} };
    },
  });
  try {
    const bootTimerId = page.window.eval("bootTimer");
    page.advance(300);
    await flush();
    assert.equal(page.document.querySelector("#boot-error"), null, "空壳阶段不能误报 api.env 不存在");

    page.window.pywebview.api = makeApi({
      env: () => { envCalls++; return { version: "0.4.5", adb: false }; },
    });
    page.advance(100);
    await flush();
    page.window.dispatchEvent(new page.window.Event("pywebviewready"));
    page.window.dispatchEvent(new page.window.Event("pywebviewready"));
    await flush();

    assert.equal(page.intervals.has(bootTimerId), false);
    assert.equal(envCalls, 1, "轮询就绪后再收到重复事件也不能二次初始化");
    assert.equal(page.document.querySelector("#main h1").textContent, "连接手机");
  } finally { page.close(); }
});

test("永不触发 pywebviewready 时，超时后渲染含版本、UA 与复制诊断（含 execCommand 回退）的错误面板（#1495）", async () => {
  const copied = [];
  const page = mountRaw({
    query: "?v=0.4.5",
    beforeParse(window) {
      Object.defineProperty(window.navigator, "clipboard", {
        configurable: true,
        value: { writeText: text => { copied.push(text); return Promise.resolve(); } },
      });
    },
  });
  try {
    page.advance(4900);
    assert.equal(page.document.querySelector("#boot-error"), null, "未到超时阈值前不出现错误面板");

    page.advance(100);
    assert.equal(page.document.querySelector("#main h1").textContent, "窗口桥没有起来");
    assert.equal(page.document.querySelector("#boot-ver").textContent, "0.4.5");
    assert.equal(page.document.querySelector("#boot-ua").textContent, CUSTOM_UA);

    await page.window.copyBootDiag();
    assert.equal(copied.length, 1);
    assert.match(copied[0], /窗口桥没有起来/);
    assert.match(copied[0], /0\.4\.5/);
    assert.match(copied[0], /EdgeWebView\/156\.0/);
    assert.match(page.document.querySelector("#boot-copy-msg").textContent, /已复制/);

    // file:// 下 navigator.clipboard 缺失时退回 execCommand('copy')
    let execCalled = 0;
    Object.defineProperty(page.window.navigator, "clipboard", { configurable: true, value: undefined });
    page.document.execCommand = cmd => { if (cmd === "copy") { execCalled++; return true; } return false; };
    assert.equal(await page.window.copyBootDiag(), true);
    assert.equal(execCalled, 1);
  } finally { page.close(); }
});

test("桥在超时之后才出现时，页面恢复正常连接页且不留错误面板（#1495）", async () => {
  const page = mountRaw();
  try {
    page.advance(5000);
    assert.ok(page.document.querySelector("#boot-error"), "5000ms 时先出现超时提示");

    page.window.pywebview = { api: makeApi({ env: () => ({ version: "0.4.5", adb: false }) }) };
    page.advance(200);
    await flush();

    assert.equal(page.document.querySelector("#main h1").textContent, "连接手机");
    assert.equal(page.document.querySelector("#boot-error"), null, "迟到的桥就绪后错误面板应当消失");
    assert.equal(page.document.querySelector("#ver").textContent, "版本 0.4.5");
  } finally { page.close(); }
});

test("初始化期间 api.env() 抛错（含 JSC 无 message 栈帧）被捕获渲染到主区域，复制走桥剪贴板（#1495）", async () => {
  const bridgeCopied = [];
  const jscError = Object.assign(new Error("数据目录权限被拒绝"), {
    name: "PermissionError",
    stack: "boot@file:///app/index.html:210:15\nglobal code@file:///app/index.html:230:5",
  });
  const page = mountRaw();
  try {
    page.window.pywebview = {
      api: makeApi({
        env: () => Promise.reject(jscError),
        copy_text: text => { bridgeCopied.push(text); return true; },
      }),
    };
    page.window.dispatchEvent(new page.window.Event("pywebviewready"));
    await flush();

    assert.equal(page.document.querySelector("#main h1").textContent, "界面运行出错");
    assert.match(page.document.querySelector("#boot-detail").textContent, /PermissionError: 数据目录权限被拒绝/);
    assert.match(page.document.querySelector("#boot-detail").textContent, /boot@file:/);

    await page.window.copyBootDiag();
    assert.equal(bridgeCopied.length, 1);
    assert.match(bridgeCopied[0], /PermissionError: 数据目录权限被拒绝/);
  } finally { page.close(); }
});

test("window.onerror 不吞 jsdomError 守卫，且与 unhandledrejection 只保留首条错误（#1495）", async () => {
  const first = mountRaw();
  try {
    first.window.setTimeout(() => { throw new Error("首条同步错误"); }, 0);
    await new Promise(resolve => setTimeout(resolve, 10));
    first.window.onerror("Uncaught Error: 第二条错误", "index.html", 20, 4, new Error("第二条错误"));

    assert.equal(first.jsdomErrors.length, 1, "window.onerror 不能返回 true 吞掉 jsdomError 守卫");
    assert.equal(first.document.querySelector("#main h1").textContent, "界面运行出错");
    assert.match(first.document.querySelector("#boot-detail").textContent, /首条同步错误/);
    assert.doesNotMatch(first.document.querySelector("#boot-detail").textContent, /第二条错误/);
  } finally { first.close(); }

  const second = mountRaw();
  try {
    const ev = new second.window.Event("unhandledrejection", { cancelable: true });
    ev.reason = new Error("未捕获的异步拒绝");
    second.window.dispatchEvent(ev);
    assert.equal(ev.defaultPrevented, true);
    assert.equal(second.document.querySelector("#main h1").textContent, "界面运行出错");
    assert.match(second.document.querySelector("#boot-detail").textContent, /未捕获的异步拒绝/);
  } finally { second.close(); }
});

test("启动完成后：运行页单拍轮询失败不毁界面，业务异常关闭遮挡弹窗并保留执行页停止按钮（#1495）", async () => {
  let polls = 0;
  const page = await openPage({
    api: {
      poll: () => {
        polls++;
        if (polls === 1) return Promise.reject(new Error("单拍瞬时抖动"));
        return pollResult({ running: true, idx: 1, total: 3, next: 1, title: "关闭营销通知", lines: ["第一行日志"] });
      },
    },
  });
  try {
    let pollTick = null;
    const origSetInterval = page.window.setInterval;
    page.window.setInterval = (fn, ms) => { pollTick = fn; return origSetInterval.call(page.window, fn, ms); };
    page.window.showRun();
    page.window.eval("clearInterval(pollJob)");
    pollTick();
    await flush();
    pollTick();
    await flush();
    assert.equal(page.document.querySelector("#boot-error"), null, "周期轮询单拍失败不能弹崩溃框");
    assert.ok(page.document.querySelector("#stopbtn"), "停止按钮仍在");
    assert.match(page.document.querySelector("#log").textContent, /第一行日志/);

    // 打开遮挡弹窗后触发未捕获异步拒绝：关掉弹窗、在顶部插入错误卡片，且不抹掉停止按钮与日志框
    page.window.modal("<h3>半截弹窗</h3>");
    assert.equal(page.document.querySelector("#modal").classList.contains("show"), true);
    const ev = new page.window.Event("unhandledrejection", { cancelable: true });
    ev.reason = new Error("弹窗回调异常");
    page.window.dispatchEvent(ev);

    assert.equal(page.document.querySelector("#modal").classList.contains("show"), false, "应关掉遮挡弹窗");
    assert.ok(page.document.querySelector("#boot-error"), "主区域顶部展示错误卡片");
    assert.match(page.document.querySelector("#boot-detail").textContent, /弹窗回调异常/);
    assert.ok(page.document.querySelector("#stopbtn"), "执行页停止按钮不被覆写抹掉");
    assert.match(page.document.querySelector("#log").textContent, /第一行日志/);
  } finally { page.close(); }
});
