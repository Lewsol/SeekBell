// ==UserScript==
// @name         SeekBell · NodeSeek 账号通知
// @namespace    SeekBell
// @version      1.0.0
// @description  将当前账号收到的新私信提醒和 @ 提醒转给自己的 SeekBell
// @match        https://www.nodeseek.com/notification*
// @connect      __SEEKBELL_CONNECT__
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @noframes
// ==/UserScript==

(() => {
  "use strict";
  const { origin, token, uid } = __SEEKBELL_SETTINGS__;
  const prefix = `bridge:${token.slice(0, 16)}:`;
  const endpoint = "/api/notification";
  const interval = 60_000;
  let busy = false;

  if (location.pathname !== "/notification") return;

  class CheckError extends Error {
    constructor(code) {
      super(code);
      this.code = code;
    }
  }

  function bridge(payload) {
    return new Promise((resolve, reject) => {
      let timer;
      const request = GM_xmlhttpRequest({
        method: "POST",
        url: `${origin}/api/account/bridge`,
        anonymous: true,
        redirect: "error",
        headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json" },
        data: JSON.stringify({ uid, ...payload }),
        onload(response) {
          clearTimeout(timer);
          try {
            const result = JSON.parse(response.responseText);
            if (response.status !== 200) throw new Error(result.error || "SeekBell 拒绝连接");
            resolve(result);
          } catch (error) {
            reject(error);
          }
        },
        onerror() {
          clearTimeout(timer);
          reject(new Error("无法连接 SeekBell"));
        },
        onabort() {
          clearTimeout(timer);
          reject(new Error("连接 SeekBell 已中止"));
        },
      });
      timer = setTimeout(() => {
        request.abort();
        reject(new Error("连接 SeekBell 超时"));
      }, 12_000);
    });
  }

  async function readNodeSeek(path, accept) {
    try {
      const response = await fetch(path, {
        credentials: "same-origin", cache: "no-store", redirect: "error", headers: { Accept: accept },
        signal: AbortSignal.timeout(12_000),
      });
      if (response.status === 401 || response.status === 403 || response.headers.get("cf-mitigated") === "challenge") {
        throw new CheckError("login");
      }
      if (!response.ok) throw new CheckError("nodeseek");
      return accept === "text/html" ? await response.text() : await response.json();
    } catch (error) {
      throw error instanceof CheckError ? error : new CheckError("nodeseek");
    }
  }

  function number(value) {
    const id = typeof value === "string" && /^[0-9]+$/.test(value) ? Number(value) : value;
    return Number.isSafeInteger(id) && id > 0 ? id : null;
  }

  async function verifyAccount() {
    const page = await readNodeSeek("/", "text/html");
    const doc = new DOMParser().parseFromString(page, "text/html");
    const script = doc.querySelector("script#temp-script")?.textContent.trim();
    if (script) {
      try {
        const config = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(script), char => char.charCodeAt(0))));
        const user = config.user ?? config.currentUser ?? config.current_user ?? config.member ?? config;
        const actual = number(user.member_id ?? user.memberID ?? user.uid ?? user.id);
        if (actual === uid) return;
        if (actual !== null) throw new CheckError("login");
      } catch (error) {
        if (error instanceof CheckError) throw error;
      }
    }
    const profile = doc.querySelector("#nsk-right-panel-container .user-card a[href*='/space/']");
    const href = profile && new URL(profile.getAttribute("href"), location.origin);
    if (href?.origin !== location.origin || number(href.pathname.match(/^\/space\/([0-9]+)\/?$/)?.[1]) !== uid) {
      throw new CheckError("login");
    }
  }

  function eventTime(value) {
    if (typeof value !== "string") throw new CheckError("nodeseek");
    const stamp = Date.parse(value) / 1000;
    if (!Number.isFinite(stamp)) throw new CheckError("nodeseek");
    return stamp;
  }

  async function readList(path, field) {
    const data = await readNodeSeek(path, "application/json");
    if (data?.success === false && /user not found|未登录|请登录/i.test(data.message ?? "")) {
      throw new CheckError("login");
    }
    const rows = data?.[field] ?? (field === "data" ? data?.atList : undefined);
    if (data?.success !== true || !Array.isArray(rows)) throw new CheckError("nodeseek");
    return { data, rows };
  }

  async function pages(kind, since) {
    const mention = kind === "mention";
    const seen = new Map();
    for (let page = 1; page <= 10; page += 1) {
      const path = `${endpoint}/${mention ? "at-me" : "message"}/list?page=${page}`;
      const { rows } = await readList(path, mention ? "data" : "msgArray");
      const before = seen.size;
      let crossed = false;
      for (const row of rows) {
        const time = eventTime(row.created_at);
        if (time < since) {
          crossed = true;
          continue;
        }
        const id = number(mention ? row.id : row.max_id);
        if (!id) throw new CheckError("nodeseek");
        seen.set(id, { row, id, time });
      }
      if (crossed || seen.size === before) return { rows: [...seen.values()], limited: false };
    }
    return { rows: [...seen.values()], limited: true };
  }

  async function mentions(since) {
    const { rows, limited } = await pages("mention", since);
    const events = rows.map(({ row, id, time }) => {
      const post = number(row.post_id);
      if (!post) throw new CheckError("nodeseek");
      return { kind: "mention", id, occurred_at: time, post_id: post,
        floor: number(row.floor_id), actor: row.commenter_name || "", title: row.title || row.post_title || "" };
    });
    return { events, limited };
  }

  async function messages(since) {
    const cursor = GM_getValue(prefix + "messages", {});
    const { rows, limited } = await pages("message", since);
    const events = [];
    let checked = 0;
    for (const { row, id } of rows.reverse()) {
      const sender = number(row.sender_id);
      const receiver = number(row.receiver_id);
      if (sender !== uid && receiver !== uid) throw new CheckError("login");
      const peer = sender === uid ? receiver : sender;
      if (!peer || peer === uid || cursor[peer] >= id) continue;
      if (checked++ >= 20) return { events, cursor, limited: true };
      const { data, rows: history } = await readList(`${endpoint}/message/with/${peer}`, "msgArray");
      if (number(data.talkTo?.member_id) !== peer) throw new CheckError("nodeseek");
      if (!history.some(item => number(item.id) === id)) throw new CheckError("nodeseek");
      for (const item of history) {
        if (number(item.receiver_id) !== uid || number(item.sender_id) !== peer) continue;
        const messageId = number(item.id);
        const received = eventTime(item.created_at);
        if (messageId && received >= since && messageId > (cursor[peer] || 0)) {
          events.push({ kind: "message", id: messageId, peer, occurred_at: received,
            actor: data.talkTo.member_name || (sender === peer ? row.sender_name : row.receiver_name) || "" });
        }
      }
      cursor[peer] = id;
    }
    return { events, cursor, limited };
  }

  async function check() {
    const config = await bridge({ action: "config" });
    if (!config.kinds.length) return "账号通知已暂停";
    const now = Date.now() / 1000;
    const events = [];
    let error = null;
    const finished = {};
    let messageCursor;
    try {
      await verifyAccount();
      for (const kind of config.kinds) {
        const previous = GM_getValue(prefix + kind + ":checked", 0);
        const since = Math.max(config.since, previous - 180);
        try {
          const result = await (kind === "mention" ? mentions(since) : messages(since));
          events.push(...result.events);
          if (kind === "message") messageCursor = result.cursor;
          if (result.limited) error ||= "limit";
          else finished[kind] = now;
        } catch (err) {
          if (err.code === "login") throw err;
          error = "nodeseek";
        }
      }
      if (events.some(event => event.kind === "mention")) await verifyAccount();
    } catch (err) {
      await bridge({ action: "events", events: [], error: err.code ?? "nodeseek" });
      return "无法确认 NodeSeek 登录身份，请检查当前账号";
    }
    events.sort((a, b) => a.occurred_at - b.occurred_at || a.id - b.id);
    for (let index = 0; index < Math.max(1, events.length); index += 200) {
      await bridge({ action: "events", events: events.slice(index, index + 200), error });
    }
    for (const [kind, time] of Object.entries(finished)) GM_setValue(prefix + kind + ":checked", time);
    if (messageCursor) GM_setValue(prefix + "messages", messageCursor);
    return error ? "有通知未能读取，详情见 SeekBell" : "SeekBell 检查完成";
  }

  async function run(manual = false) {
    if (busy) return;
    async function tick() {
      if (!manual && Date.now() - GM_getValue(prefix + "last_attempt", 0) < interval) return;
      busy = true;
      GM_setValue(prefix + "last_attempt", Date.now());
      try {
        const status = await check();
        if (manual) alert(status);
      } catch {
        if (manual) alert("无法连接 SeekBell，请检查网络或重新下载配对脚本");
      } finally {
        busy = false;
      }
    }
    if (navigator.locks) {
      await navigator.locks.request("seekbell:" + prefix, { ifAvailable: true }, lock => lock ? tick() : undefined);
    } else {
      await tick();
    }
  }

  GM_registerMenuCommand("立即检查 SeekBell 账号通知", () => void run(true));
  void run();
  setInterval(() => void run(), interval);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void run(); });
})();
