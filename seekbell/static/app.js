"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const editor = $("#editor");
const content = $("#content");
const login = $("#login");
const app = $("#app");
const views = {
  rules: ["订阅规则", "按关键词筛选 NodeSeek 新帖，并投递到选定的渠道。"],
  account: ["账号通知", "把 NodeSeek 收到的私信提醒和 @ 提醒转发到已选渠道。"],
  channels: ["通知渠道", "配置接收提醒的位置，并发送测试消息验证连接。"],
  deliveries: ["投递记录", "查看最近 100 条订阅通知及其发送结果。"],
};
const kinds = {
  telegram: "Telegram", wecom: "企业微信", smtp: "SMTP 邮件", feishu: "飞书", webhook: "自定义 Webhook",
};
const deliveryStatus = {
  pending: ["待投递", "neutral"], sending: ["投递中", "neutral"], sent: ["已发送", "green"],
  failed: ["投递失败", "red"], unknown: ["结果未确认", "amber"], cancelled: ["已取消", "neutral"],
};
const escapeMap = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = value => String(value ?? "").replace(/[&<>"']/g, char => escapeMap[char]);
const time = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" });
const dateText = stamp => stamp ? time.format(stamp * 1000) : "—";
let state;
let requestNumber = 0;
let toastTimer;

function toast(message, error = false) {
  const notice = $("#toast");
  notice.textContent = message;
  notice.classList.toggle("is-error", error);
  notice.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { notice.hidden = true; }, error ? 6500 : 3500);
}

async function api(path, body) {
  const request = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": state?.csrf ?? "" },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, request);
  const result = await response.json();
  if (!response.ok) {
    if (response.status === 401 && path !== "/api/login") showLogin();
    throw new Error(result.error ?? "操作失败");
  }
  return result;
}

function showLogin() {
  state = undefined;
  app.hidden = true;
  if (editor.open) editor.close();
  if (login.hidden) {
    login.hidden = false;
    $("#login-form input").focus();
  }
}

async function refresh(showError = false) {
  const number = ++requestNumber;
  try {
    const next = await api("/api/state");
    if (number !== requestNumber) return;
    const firstLoad = app.hidden;
    const changed = JSON.stringify(state) !== JSON.stringify(next);
    state = next;
    login.hidden = true;
    app.hidden = false;
    if (firstLoad || changed) render();
  } catch (error) {
    if (showError && number === requestNumber) toast(error.message, true);
    if (app.hidden && login.hidden) showLogin();
  }
}

function boardName(slug) {
  return Object.hasOwn(state.boards, slug) ? state.boards[slug] : slug;
}

function chips(items, tone = "") {
  return items.map(item => `<span class="chip ${tone}">${esc(item)}</span>`).join("");
}

function emptyState(title, description, symbol) {
  return `<div class="empty"><div class="empty-icon" aria-hidden="true">${symbol}</div>
    <h2>${title}</h2><p class="muted">${description}</p></div>`;
}

function overview() {
  const feed = state.feed;
  const enabled = state.rules.filter(rule => rule.enabled).length;
  const indicator = feed.last_error ? "检查失败" : feed.initialized ? "上次检查成功" : "等待首次检查";
  const tone = feed.last_error ? "red" : feed.initialized ? "green" : "neutral";
  return `<section class="overview" aria-label="运行概览">
    <div class="metric">
      <div class="metric-label">NodeSeek RSS <span class="chip ${tone} status-dot">${indicator}</span></div>
      <div class="metric-time">${dateText(feed.last_checked_at)}</div>
      <div class="metric-foot">最近检查
        <button type="button" class="button link" data-action="check" ${feed.check_pending ? "disabled" : ""}>
          ${feed.check_pending ? "检查排队中" : "立即检查"}
        </button>
      </div>
    </div>
    <div class="metric"><div class="metric-label">启用规则</div>
      <div class="metric-number">${enabled}<span> / ${state.rules.length}</span></div>
      <div class="metric-foot">已启用 / 全部规则</div>
    </div>
    <div class="metric"><div class="metric-label">通知渠道</div>
      <div class="metric-number">${state.channels.length}</div>
      <div class="metric-foot"><a href="#channels">管理渠道 <span aria-hidden="true">↗</span></a></div>
    </div>
  </section>
  ${feed.last_error ? `<div class="error-banner" role="status">
    <strong>${esc(feed.last_error)}</strong><span>最近成功：${dateText(feed.last_success_at)} · 系统将自动重试</span>
  </div>` : ""}`;
}

function rulesPage() {
  const channelMap = new Map(state.channels.map(channel => [channel.id, channel.name]));
  const rows = state.rules.map(rule => `<tr>
    <td><div class="row-title">${esc(rule.name)}</div>
      <div class="row-detail">${rule.blocked.length ? `屏蔽 ${esc(rule.blocked.join("、"))}` : "无屏蔽词"}</div></td>
    <td><div class="chip-row">${rule.keywords.map(term => chips([term], "green")).join('<span class="plus">+</span>')}</div></td>
    <td><div class="chip-row">${chips(rule.boards.length ? rule.boards.map(boardName) : ["全部版块"])}</div></td>
    <td><div class="chip-row">${chips(rule.channel_ids.map(id => channelMap.get(id) ?? "渠道已删除"))}</div></td>
    <td><label class="switch">
      <input type="checkbox" data-toggle="${rule.id}" aria-label="${esc(rule.name)}启停" ${rule.enabled ? "checked" : ""}>
      <span class="switch-track"></span><span>${rule.enabled ? "启用" : "停用"}</span></label></td>
    <td><div class="actions">
      <button type="button" class="button plain" data-action="edit-rule" data-id="${rule.id}">编辑</button>
      <button type="button" class="button plain danger" data-action="delete-rule" data-id="${rule.id}">删除</button>
    </div></td></tr>`).join("");
  return `${overview()}<section class="panel">
    <div class="panel-top"><h2>规则列表 <span class="count">${state.rules.length}</span></h2>
      <button type="button" class="button primary" data-action="new-rule"><span aria-hidden="true">＋</span> 新建规则</button></div>
    ${rows ? `<div class="table-wrap"><table><thead><tr><th>规则名称</th><th>关键词</th><th>版块</th>
      <th>通知渠道</th><th>状态</th><th class="align-right">操作</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : emptyState("还没有订阅规则", "添加关键词、版块和通知渠道，开始接收新帖提醒。", "☷")}
  </section>`;
}

function channelsPage() {
  const rows = state.channels.map(channel => {
    const target = channel.kind === "telegram" ? channel.config.chat_id
      : channel.kind === "smtp" ? channel.config.recipient
      : channel.kind === "webhook" ? `Webhook · ${channel.config.method || "POST"}`
      : "Webhook 已配置";
    return `<tr><td class="row-title">${esc(channel.name)}</td><td>${chips([kinds[channel.kind]])}</td>
      <td class="muted">${esc(target)}</td><td><div class="actions">
      <button type="button" class="button plain" data-action="test-channel" data-id="${channel.id}">发送测试</button>
      <button type="button" class="button plain" data-action="edit-channel" data-id="${channel.id}">编辑</button>
      <button type="button" class="button plain danger" data-action="delete-channel" data-id="${channel.id}">删除</button>
    </div></td></tr>`;
  }).join("");
  return `<section class="panel">
    <div class="panel-top"><h2>渠道列表 <span class="count">${state.channels.length}</span></h2>
    <button type="button" class="button primary" data-action="new-channel"><span aria-hidden="true">＋</span> 新建渠道</button></div>
    ${rows ? `<div class="table-wrap"><table><thead><tr><th>渠道名称</th><th>类型</th><th>接收位置</th>
      <th class="align-right">操作</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : emptyState("还没有通知渠道", "添加 Telegram、企业微信、邮件、飞书或自定义 Webhook，供订阅规则选择。", "↗")}
  </section>`;
}

function accountPage() {
  const account = state.account;
  const paused = !account.channel_ids.length || (!account.mentions && !account.messages);
  const recent = account.last_contact_at && Date.now() / 1000 - account.last_contact_at < 180;
  let status = ["未配对", "neutral"];
  if (account.paired_at && paused) status = ["已暂停", "neutral"];
  else if (account.paired_at && !account.last_contact_at) status = ["等待浏览器连接", "neutral"];
  else if (account.paired_at && !recent) status = ["浏览器未连接", "amber"];
  else if (account.paired_at && account.last_error) status = ["检查失败", "red"];
  else if (account.paired_at && account.last_success_at) status = ["已连接", "green"];
  else if (account.paired_at) status = ["等待首次检查", "neutral"];
  const channels = state.channels.filter(channel => account.channel_ids.includes(channel.id));
  const pairs = [
    ["NodeSeek UID", account.uid || "未设置"],
    ["通知类型", [account.messages && "私信提醒", account.mentions && "@ 提醒"].filter(Boolean).join("、") || "未启用"],
    ["接收渠道", channels.map(channel => channel.name).join("、") || "未选择"],
    ["最近成功检查", dateText(account.last_success_at)],
  ];
  return `<section class="panel">
    <div class="panel-top"><h2>通知设置 ${chips([status[0]], status[1])}</h2>
      <button type="button" class="button primary" data-action="edit-account">编辑设置</button></div>
    <div class="account-body">
      <dl class="account-details">${pairs.map(([name, value]) => `<div><dt>${name}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>
      ${account.last_error ? `<p class="form-error" role="status">${esc(account.last_error)}</p>` : ""}
    </div>
  </section>
  <section class="panel account-setup">
    <div class="panel-top"><h2>浏览器配对</h2></div>
    <div class="account-body">
      <ol class="setup-steps">
        <li>保存 NodeSeek UID、通知类型和接收渠道。</li>
        <li>下载配对脚本，在 Tampermonkey 的「实用工具」中导入。</li>
        <li>登录 NodeSeek，打开 <a href="https://www.nodeseek.com/notification" target="_blank" rel="noopener noreferrer">通知页 ↗</a> 并保持标签页打开。</li>
      </ol>
      <p class="muted">转发包含发件人或帖子标题和查看链接。私信正文保留在 NodeSeek。</p>
      <div class="account-buttons">
        <button type="button" class="button secondary" data-action="pair-account" ${paused || !account.uid ? "disabled" : ""}>
          ${account.paired_at ? "重新配对并下载" : "下载配对脚本"}
        </button>
        ${account.paired_at ? '<button type="button" class="button plain danger" data-action="revoke-account">解除配对</button>' : ""}
      </div>
    </div>
  </section>`;
}

function deliveriesPage() {
  const rows = state.deliveries.map(delivery => {
    const [label, tone] = deliveryStatus[delivery.status] ?? [delivery.status, "neutral"];
    return `<tr><td><a class="row-title post-link" href="${esc(delivery.url)}" target="_blank" rel="noopener noreferrer">
      ${esc(delivery.title)} <span aria-hidden="true">↗</span></a>
      <div class="row-detail">${delivery.account_notice ? "账号通知"
        : esc(delivery.boards.map(boardName).join("、") || "未标注版块")}</div></td>
      <td><div class="chip-row">${chips(delivery.rule_names, "green")}</div></td>
      <td>${esc(delivery.channel_name)}</td>
      <td>${chips([label], tone)}${delivery.error ? `<div class="row-detail">${esc(delivery.error)}</div>` : ""}</td>
      <td class="time-cell">${dateText(delivery.finished_at || delivery.created_at)}</td></tr>`;
  }).join("");
  return `<section class="panel">
    <div class="panel-top"><h2>最近通知 <span class="count">${state.deliveries.length}</span></h2></div>
    ${rows ? `<div class="table-wrap"><table><thead><tr><th>通知内容</th><th>规则 / 类型</th><th>通知渠道</th>
      <th>投递状态</th><th>时间</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : emptyState("暂无投递记录", "收到新帖订阅或账号提醒后，会在这里显示投递结果。", "◷")}
  </section>`;
}

function render() {
  if (!state) return;
  const hash = location.hash.slice(1);
  const view = Object.hasOwn(views, hash) ? hash : "rules";
  const [title, subtitle] = views[view];
  $("#breadcrumb").textContent = title;
  document.querySelectorAll("[data-view]").forEach(link => {
    if (link.dataset.view === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  const workspace = { rules: rulesPage, account: accountPage, channels: channelsPage, deliveries: deliveriesPage };
  content.innerHTML = `<div class="page-heading"><h1>${title}</h1><p>${subtitle}</p></div>${workspace[view]()}`;
}

function dialog(title, fields, onSubmit) {
  editor.innerHTML = `<form id="editor-form">
    <div class="dialog-top"><h2 id="editor-title">${title}</h2>
      <button type="button" class="button plain close" data-close aria-label="关闭">×</button></div>
    <div class="dialog-body">${fields}<p class="form-error" role="alert" hidden></p><p class="form-ok" role="status" hidden></p></div>
    <div class="dialog-footer"><button type="button" class="button secondary" data-close>取消</button>
      <button type="submit" class="button primary">保存</button></div></form>`;
  editor.querySelectorAll("[data-close]").forEach(button => { button.onclick = () => editor.close(); });
  const form = $("#editor-form", editor);
  form.onsubmit = event => submitForm(event, async data => {
    await onSubmit(data);
    editor.close();
    toast("已保存");
    await refresh(true);
  });
  editor.showModal();
  return form;
}

function checkbox(name, value, label, checked) {
  return `<label class="option"><input type="checkbox" name="${name}" value="${esc(value)}" ${checked ? "checked" : ""}>
    <span>${esc(label)}</span></label>`;
}

function splitTerms(value) {
  return value.split(/[,，\r\n]+|\s+\+\s+/u).map(item => item.trim()).filter(Boolean);
}

function accountEditor() {
  const account = state.account;
  if (!state.channels.length) {
    location.hash = "channels";
    toast("请先添加一个通知渠道");
    channelEditor();
    return;
  }
  dialog("编辑账号通知", `
    <label>NodeSeek UID <input name="uid" inputmode="numeric" pattern="[0-9]+" required
      value="${esc(account.uid)}" placeholder="个人主页链接末尾的数字">
      <small>例如个人主页 /space/12345 的 UID 是 12345。</small></label>
    <fieldset><legend>通知类型 <small>取消全部勾选可暂停</small></legend><div class="choices">
      ${checkbox("messages", "1", "私信提醒", account.messages)}
      ${checkbox("mentions", "1", "@ 提醒", account.mentions)}
    </div></fieldset>
    <fieldset><legend>接收渠道</legend><div class="choices">
      ${state.channels.map(channel => checkbox("channels", channel.id, channel.name,
        account.channel_ids.includes(channel.id))).join("")}
    </div></fieldset>`,
  data => api("/api/account/settings", {
    uid: Number(data.get("uid")), messages: data.has("messages"), mentions: data.has("mentions"),
    channel_ids: data.getAll("channels").map(Number),
  }));
}

function ruleEditor(rule) {
  if (!state.channels.length) {
    location.hash = "channels";
    toast("请先添加一个通知渠道");
    channelEditor();
    return;
  }
  const boards = { ...state.boards };
  for (const slug of rule?.boards ?? []) {
    if (!Object.hasOwn(boards, slug)) Object.defineProperty(boards, slug, { value: slug, enumerable: true });
  }
  dialog(rule ? "编辑规则" : "新建规则", `
    <label>规则名称<input name="name" maxlength="80" required value="${esc(rule?.name)}" placeholder="例如 DMIT 补货"></label>
    <label>关键词<textarea name="keywords" rows="2" required placeholder="dmit + corona">${esc(rule?.keywords.join("\n"))}</textarea>
      <small>换行、逗号或两侧带空格的「+」分隔。所有词都出现才会命中。</small></label>
    <label>屏蔽词<textarea name="blocked" rows="2" placeholder="例如 已出">${esc(rule?.blocked.join("\n"))}</textarea>
      <small>出现任意一个屏蔽词时跳过。可留空。</small></label>
    <fieldset><legend>版块 <small>可多选，留空时匹配全部版块</small></legend><div class="choices">
      ${Object.entries(boards).map(([slug, name]) =>
        checkbox("boards", slug, name === slug ? slug : `${name} · ${slug}`, rule?.boards.includes(slug))).join("")}
    </div></fieldset>
    <fieldset><legend>通知渠道 <small>至少选择一个</small></legend><div class="choices">
      ${state.channels.map(channel =>
        checkbox("channels", channel.id, channel.name, rule?.channel_ids.includes(channel.id))).join("")}
    </div></fieldset>
    ${checkbox("enabled", "1", "启用规则", rule?.enabled ?? true)}`,
  data => api(rule ? `/api/rules/${rule.id}` : "/api/rules", {
    name: data.get("name"), keywords: splitTerms(data.get("keywords")), blocked: splitTerms(data.get("blocked")),
    boards: data.getAll("boards"), channel_ids: data.getAll("channels").map(Number), enabled: data.has("enabled"),
  }));
}

function channelFields(kind, saved) {
  const cfg = saved?.config ?? {};
  const field = (label, key, attrs = "", value = cfg[key]) =>
    `<label>${label}<input name="${key}" value="${esc(value)}" ${attrs}></label>`;
  const secret = (label, key, optional = false, placeholder = "", hint = "") => {
    const exists = saved?.saved_secrets.includes(key);
    const attr = exists ? 'placeholder="留空保留已保存的值"'
      : `${optional ? "" : "required"}${placeholder ? ` placeholder="${esc(placeholder)}"` : ""}`;
    return `<label>${label}<input name="${key}" value="" type="password" autocomplete="off" ${attr}>${hint}</label>
      ${exists && optional ? checkbox(`clear_${key}`, "1", `清除已保存的${label}`, false) : ""}`;
  };
  if (kind === "telegram") {
    return `${secret("Bot Token", "token")}${field("Chat ID", "chat_id", 'required placeholder="-1001234567890 或 @channel"')}`;
  }
  if (kind === "wecom") return secret("企业微信群机器人 Webhook", "url");
  if (kind === "feishu") return `${secret("自定义机器人 Webhook", "url")}${secret("签名密钥（可选）", "secret", true)}`;
  if (kind === "webhook") {
    const method = (cfg.method || "POST").toUpperCase();
    const hasHeaders = saved?.saved_secrets.includes("headers");
    return `<label>请求方式<select name="method">
        <option value="POST" ${method === "POST" ? "selected" : ""}>POST（JSON 请求体）</option>
        <option value="GET" ${method === "GET" ? "selected" : ""}>GET（URL 占位符 / 查询参数）</option>
      </select></label>
      ${secret("Webhook 地址（HTTPS）", "url", false, "https://example.com/webhook", '<small id="webhook-url-hint"></small>')}
      <label>自定义请求头（可选）<textarea name="headers" class="code" rows="3" autocomplete="off"
        placeholder="${hasHeaders ? "留空保留已保存的请求头" : "Authorization: Bearer token&#10;X-API-Key: value"}"></textarea>
        <small>每行一条，格式为「Header-Name: Value」。保存后按密钥隐藏，留空保留已保存的值。</small></label>
      ${hasHeaders ? checkbox("clear_headers", "1", "清除已保存的自定义请求头", false) : ""}
      <label>自定义 JSON 模板（可选）<textarea name="template" class="code" rows="5">${esc(cfg.template)}</textarea>
        <small id="webhook-template-hint"></small></label>`;
  }
  return `<div class="form-grid">${field("SMTP 主机", "host", 'required placeholder="smtp.example.com"')}
    ${field("端口", "port", 'type="number" required min="1" max="65535"', cfg.port ?? 465)}</div>
    <label>连接方式<select name="mode">
    ${Object.entries({ tls: "SSL/TLS", starttls: "STARTTLS", plain: "无加密" }).map(([value, name]) =>
      `<option value="${value}" ${(cfg.mode ?? "tls") === value ? "selected" : ""}>${name}</option>`).join("")}
    </select></label>
    <div class="form-grid">${field("发件人邮箱", "sender", 'type="email" required')}
      ${field("收件人邮箱", "recipient", 'type="email" required')}</div>
    ${field("用户名（可选）", "username", 'autocomplete="off"')}${secret("密码或应用专用密码（可选）", "password", true)}`;
}

function channelEditor(channel) {
  function extract(data) {
    const { name, kind, ...config } = Object.fromEntries(data);
    for (const key of ["clear_secret", "clear_password", "clear_headers"]) config[key] = data.has(key);
    return { name, kind, config };
  }
  const form = dialog(channel ? "编辑通知渠道" : "新建通知渠道", `
    <label>渠道名称<input name="name" maxlength="80" required value="${esc(channel?.name)}" placeholder="例如 我的 Telegram"></label>
    <label>渠道类型<select name="kind">${Object.entries(kinds).map(([key, label]) =>
      `<option value="${key}" ${key === channel?.kind ? "selected" : ""}>${label}</option>`).join("")}</select></label>
    <div id="channel-fields" class="dynamic-fields"></div>`, data => {
    const payload = extract(data);
    return api(channel ? `/api/channels/${channel.id}` : "/api/channels", payload);
  });
  const footer = $(".dialog-footer", form);
  const testButton = document.createElement("button");
  testButton.type = "button";
  testButton.className = "button secondary dialog-left";
  testButton.textContent = "发送测试";
  testButton.hidden = true;
  footer.prepend(testButton);

  const error = $(".form-error", form);
  const ok = $(".form-ok", form);
  testButton.onclick = async () => {
    const { kind, config } = extract(new FormData(form));
    error.hidden = true;
    ok.hidden = true;
    testButton.disabled = true;
    testButton.textContent = "测试中…";
    try {
      const result = await api("/api/channels/test", { channel_id: channel?.id ?? null, kind, config });
      const method = (config.method || "POST").toUpperCase();
      ok.textContent = result.status ? `测试成功（${method} · HTTP ${result.status}）` : `测试成功（${method}）`;
      ok.hidden = false;
    } catch (err) {
      error.textContent = err.message || "测试失败，请检查配置";
      error.hidden = false;
    } finally {
      testButton.disabled = false;
      testButton.textContent = "发送测试";
    }
  };

  const type = form.elements.kind;
  const fields = $("#channel-fields", form);
  function update() {
    error.hidden = true;
    ok.hidden = true;
    fields.innerHTML = channelFields(type.value, channel?.kind === type.value ? channel : undefined);
    testButton.hidden = type.value !== "webhook";
    const method = form.elements.method;
    if (method) {
      const updateMethodHints = () => {
        const isGet = method.value === "GET";
        $("#webhook-url-hint", form).textContent = isGet
          ? "支持在地址路径或查询参数中直接嵌入 {{title}}、{{text}}、{{url}} 等占位符（自动 URL 编码）。"
          : "以 POST 发送 JSON 请求体，地址中也支持嵌入 {{title}} 等占位符。";
        $("#webhook-template-hint", form).textContent = isGet
          ? "可选：留空且地址无占位符时自动附加默认查询参数；填写合法 JSON 对象可映射为自定义查询参数名。可用占位符：{{title}}、{{text}}、{{url}}、{{boards}}、{{rules}}、{{event}}、{{timestamp}}、{{time_utc}}、{{time_bj}}。"
          : "可选：留空发送默认结构化 JSON；填写合法 JSON 对象自定义请求体。可用占位符：{{title}}、{{text}}、{{url}}、{{boards}}、{{rules}}、{{event}}、{{timestamp}}、{{time_utc}}、{{time_bj}}。";
        form.elements.template.placeholder = isGet
          ? '留空即可，或填 JSON 映射查询参数，例如：\n{"title": "{{title}}", "msg": "{{text}}"}'
          : '留空发送默认结构化 JSON，例如：\n{"content": "{{text}}"}';
      };
      method.onchange = updateMethodHints;
      updateMethodHints();
    }
    const mode = form.elements.mode;
    if (mode) {
      const ports = { tls: "465", starttls: "587", plain: "25" };
      let previous = mode.value;
      mode.onchange = () => {
        const port = form.elements.port;
        if (port.value === ports[previous]) port.value = ports[mode.value];
        previous = mode.value;
      };
    }
  }
  type.onchange = update;
  update();
}

async function submitForm(event, send) {
  event.preventDefault();
  const form = event.currentTarget;
  const error = $(".form-error", form);
  const ok = $(".form-ok", form);
  const submit = $('button[type="submit"]', form);
  error.hidden = true;
  if (ok) ok.hidden = true;
  submit.disabled = true;
  try {
    await send(new FormData(form));
  } catch (err) {
    error.textContent = err.message || "操作失败，请重试";
    error.hidden = false;
  } finally {
    submit.disabled = false;
  }
}

$("#login-form").onsubmit = event => submitForm(event, async data => {
  await api("/api/login", { password: data.get("password") });
  $("#login-form").reset();
  await refresh(true);
});
$("#logout").onclick = async () => {
  try {
    await api("/api/logout", {});
    ++requestNumber;
    showLogin();
  } catch (error) {
    toast(error.message, true);
  }
};

content.onchange = async event => {
  const input = event.target.closest("[data-toggle]");
  if (!input) return;
  input.disabled = true;
  try {
    await api(`/api/rules/${input.dataset.toggle}/toggle`, { enabled: input.checked });
    await refresh(true);
  } catch (error) {
    input.checked = !input.checked;
    toast(error.message, true);
  } finally {
    input.disabled = false;
  }
};

content.onclick = async event => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const { action } = button.dataset;
  const id = Number(button.dataset.id);
  const rule = state.rules.find(item => item.id === id);
  const channel = state.channels.find(item => item.id === id);
  if (action === "new-rule" || action === "edit-rule") return ruleEditor(rule);
  if (action === "new-channel" || action === "edit-channel") return channelEditor(channel);
  if (action === "edit-account") return accountEditor();
  if (action === "pair-account") {
    if (state.account.paired_at && !window.confirm("重新配对会让旧脚本失效，继续下载新脚本？")) return;
    button.disabled = true;
    try {
      const { script } = await api("/api/account/pair", { origin: location.origin });
      const url = URL.createObjectURL(new Blob([script], { type: "text/javascript" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "seekbell-nodeseek.user.js";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 30_000);
      toast("已生成脚本，请在 Tampermonkey 中导入");
      await refresh(true);
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
    return;
  }
  if (action === "revoke-account" && !window.confirm("解除浏览器配对并停止接收账号通知？")) return;
  if (action === "delete-rule" && !window.confirm(`删除规则「${rule.name}」？`)) return;
  if (action === "delete-channel" && !window.confirm(`删除渠道「${channel.name}」？`)) return;
  const operations = {
    check: ["/api/check", "已安排 RSS 检查"],
    "delete-rule": [`/api/rules/${id}/delete`, "已删除规则"],
    "delete-channel": [`/api/channels/${id}/delete`, "已删除渠道"],
    "test-channel": [`/api/channels/${id}/test`, "渠道已接受测试消息"],
    "revoke-account": ["/api/account/revoke", "已解除浏览器配对"],
  };
  const [path, success] = operations[action];
  button.disabled = true;
  if (action === "test-channel") button.textContent = "发送中…";
  try {
    const result = await api(path, {});
    toast(action === "test-channel" && result.status ? `${success}（HTTP ${result.status}）` : success);
    if (action !== "test-channel") await refresh(true);
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    if (action === "test-channel") button.textContent = "发送测试";
  }
};

window.addEventListener("hashchange", render);
refresh();
setInterval(() => { if (state && !document.hidden) refresh(); }, 7000);
document.addEventListener("visibilitychange", () => { if (state && !document.hidden) refresh(); });
setInterval(() => { if (state && !document.hidden && location.hash === "#account") render(); }, 30_000);
