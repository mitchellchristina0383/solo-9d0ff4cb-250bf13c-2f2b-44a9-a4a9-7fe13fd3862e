// 风机振动记录复核 —— 前端逻辑
const $ = (id) => document.getElementById(id);

function showMsg(el, text, kind) {
  el.textContent = text;
  el.className = `msg show ${kind}`;
}
function hideMsg(el) {
  el.className = "msg";
}

async function loadSegments() {
  const resp = await fetch("/api/segments");
  const data = await resp.json();
  $("data-version").textContent = data.version;
  const body = $("seg-body");
  body.innerHTML = "";
  for (const s of data.segments) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${s.name}${s.missing ? ' <span class="pill skipped">缺失</span>' : ""}</td>` +
      `<td class="mono">${s.filename}</td>` +
      `<td>${s.min_value}</td><td>${s.max_value}</td><td>${s.record_count}</td>`;
    body.appendChild(tr);
  }
  const hint = $("seg-hint");
  if (data.missing_segments && data.missing_segments.length) {
    hint.style.display = "block";
    hint.textContent = `当前版本 v${data.version} 缺少 ${data.missing_segments.length} 个段文件：` +
      data.missing_segments.map((m) => m.name).join("、") +
      "；涉及这些段的区间查询会报缺段，其余查询照常。可在下方 ④ 重建。";
  } else {
    hint.style.display = "none";
  }
  return data;
}

// ------------------------------------------------------------------ 缺失段重建
let repairCandidates = null;

async function loadRepairCandidates() {
  const resp = await fetch("/api/repair/candidates");
  const data = await resp.json();
  repairCandidates = data;
  const segBox = $("repair-segments");
  const sel = $("r-ancestor");
  const statusEl = $("repair-status");

  if (!data.missing_segments.length) {
    segBox.innerHTML = `<span style="color:var(--ok)">当前版本 v${data.version} 没有缺失段，无需重建。</span>`;
    sel.innerHTML = "";
    $("btn-repair").disabled = true;
    if (!statusEl.textContent) {
      statusEl.className = "msg show warn";
      statusEl.textContent = "提示：可用 scripts/demo.py --repair-demo 或在数据卷中删除某个 CSV 后，刷新本页体验重建。";
    }
    return;
  }
  $("btn-repair").disabled = false;
  segBox.innerHTML = data.missing_segments
    .map((m) => `<label style="display:inline-block;margin-right:14px;color:#1f2328">` +
      `<input type="checkbox" class="repair-seg" value="${m.name}" checked /> ${m.name}（${m.filename}）</label>`)
    .join("");
  sel.innerHTML = data.ancestors.length
    ? data.ancestors
        .map((a) => {
          const ok = a.chain_intact && a.segments_readable;
          const corr = a.correction
            ? `　含更正 ${a.correction.record_id} ${a.correction.old_value}→${a.correction.new_value}`
            : "　初始版本，无更正";
          const bad = ok ? "" : `　⚠ ${a.chain_error || "CSV 不可读"}`;
          return `<option value="${a.version}" ${ok ? "" : "disabled"}>v${a.version}${corr}${bad}</option>`;
        })
        .join("")
    : `<option value="">没有可用的祖先版本</option>`;
  const firstOk = data.ancestors.find((a) => a.chain_intact && a.segments_readable);
  if (firstOk) sel.value = String(firstOk.version);
  statusEl.className = data.ancestors.length && !firstOk ? "msg show warn" : "msg show err";
  statusEl.textContent = "检测到缺段：" + data.missing_segments.map((m) => m.name).join("、") +
    (firstOk
      ? "。请选择祖先版本后重建；断档或核对不符会被拒绝并保留原状态。"
      : "。但没有链路完整且 CSV 可读的祖先版本，请先恢复缺失的旧版本文件后重试。");
}

function selectedRepairSegments() {
  return Array.from(document.querySelectorAll(".repair-seg:checked")).map((el) => el.value);
}

async function doRepair() {
  const statusEl = $("repair-status");
  const detail = $("repair-detail");
  const ancestor = $("r-ancestor").value;
  const segments = selectedRepairSegments();
  if (!ancestor) {
    showMsg(statusEl, "请选择一个祖先版本", "err");
    return;
  }
  if (!segments.length) {
    showMsg(statusEl, "请至少选择一个要重建的段", "err");
    return;
  }
  const resp = await fetch("/api/repair", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ancestor_version: Number(ancestor),
      segments,
      simulate_write_failure: $("r-fail").checked,
    }),
  });
  const data = await resp.json();
  detail.style.display = "block";
  if (!resp.ok) {
    showMsg(statusEl, `重建未生效：${data.error}（当前仍为 v${data.version ?? "?"}）`, "err");
    detail.innerHTML = `<p class="muted">原因类型：<span class="mono">${data.kind || "error"}</span>；未发布新版本，旧状态保持不变。</p>`;
    await loadSegments();
    return;
  }
  const corrections = data.verified_corrections || [];
  const checks = data.checks || [];
  showMsg(
    statusEl,
    `重建成功并发布 v${data.version}：从 v${data.ancestor_version} 恢复 ${data.repaired_segments.join("、")}，` +
      `逐笔核对 ${corrections.length} 次更正，行数与极值均与当前清单一致。`,
    "ok"
  );
  detail.innerHTML =
    `<p><b>逐笔核对的更正：</b></p>` +
    (corrections.length
      ? `<table><thead><tr><th>版本</th><th>记录号</th><th>段</th><th>更正前</th><th>更正后</th></tr></thead><tbody>` +
        corrections.map((c) => `<tr><td>v${c.version}</td><td>${c.record_id}</td><td>${c.shift}</td>` +
          `<td>${c.old_value}</td><td>${c.new_value}</td></tr>`).join("") +
        `</tbody></table>`
      : `<p class="muted">祖先版本与当前版本之间没有影响重建段的更正。</p>`) +
    `<p style="margin-top:10px"><b>行数/极值核对：</b></p>` +
    `<table><thead><tr><th>段</th><th>项目</th><th>重建值</th><th>当前清单</th><th>结果</th></tr></thead><tbody>` +
    checks.map((c) => `<tr><td>${c.segment}</td><td>${c.field}</td><td>${c.rebuilt}</td>` +
      `<td>${c.expected}</td><td>${c.ok ? "✓ 一致" : "✗ 不符"}</td></tr>`).join("") +
    `</tbody></table>` +
    `<p class="muted">当前可查询版本：v${data.version}（重启后仍可查询恢复的读数）</p>`;
  await loadSegments();
  await loadRepairCandidates();
}

async function doQuery() {
  hideMsg($("query-msg"));
  const low = $("q-low").value;
  const high = $("q-high").value;
  let resp;
  try {
    resp = await fetch(`/api/query?low=${encodeURIComponent(low)}&high=${encodeURIComponent(high)}`);
  } catch (e) {
    showMsg($("query-msg"), `查询请求失败: ${e}`, "err");
    return;
  }
  const data = await resp.json();
  if (!resp.ok) {
    if (data.kind === "missing_segment") {
      const names = (data.missing_segments || []).map((m) => m.name).join("、");
      showMsg($("query-msg"), `${data.error}（缺段：${names}）`, "err");
    } else {
      showMsg($("query-msg"), data.error || "查询失败", "err");
    }
    $("query-result").style.display = "none";
    return;
  }
  $("query-result").style.display = "block";
  $("r-version").textContent = data.version;
  $("r-count").textContent = data.hits.length;
  $("r-hits").innerHTML = data.hits
    .map((h) => `<tr><td>${h.record_id}</td><td>${h.shift}</td><td>${h.vibration}</td><td>${h.note}</td>`)
    .join("") || `<tr><td colspan="4" class="muted">无命中</td></tr>`;

  const skipNames = new Set(data.skipped_segments.map((s) => s.name));
  $("r-skipped").innerHTML = data.skipped_segments.length
    ? data.skipped_segments
        .map((s) => `<span class="pill skipped">${s.name} 范围 ${s.min_value}~${s.max_value} 与区间不相交，未打开</span>`)
        .join(" ")
    : `<span class="muted">无剪枝，全部段都参与了过滤</span>`;

  const considered = data.considered_segments.map((s) => s.name);
  $("r-files").innerHTML = data.opened_files
    .map((p, i) => `<li class="mono">${p} <span class="pill open">${considered[i] || ""}</span></li>`)
    .join("");
}

async function lookupRecord() {
  hideMsg($("correct-msg"));
  const id = $("c-id").value.trim();
  if (!id) {
    showMsg($("correct-msg"), "请输入记录号", "err");
    return;
  }
  const resp = await fetch(`/api/records/${encodeURIComponent(id)}`);
  const data = await resp.json();
  if (!resp.ok) {
    $("correct-preview").classList.remove("show");
    showMsg($("correct-msg"), data.error || "读取失败", "err");
    return;
  }  $("correct-preview").classList.add("show");
  $("p-version").textContent = data.version;
  $("p-id").textContent = data.record.record_id;
  $("p-shift").textContent = data.record.shift;
  $("p-old").textContent = data.record.vibration;
  $("c-value").value = data.record.vibration;
  showMsg($("correct-msg"), "已读取当前值。可暂停，先去左侧试查，再回来提交或模拟失败。", "warn");
}

async function submitCorrect() {
  const id = $("c-id").value.trim();
  const value = $("c-value").value;
  const simulateFailure = $("c-fail").checked;
  const resp = await fetch("/api/correct", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ record_id: id, new_value: value, simulate_failure: simulateFailure }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    showMsg($("correct-msg"), `更正未生效：${data.error}`, "err");
  } else {
    showMsg(
      $("correct-msg"),
      `更正成功并已发布 v${data.version}：${data.record_id} ${data.old_value} → ${data.new_value}（${data.segment}）`,
      "ok"
    );
    $("correct-preview").classList.remove("show");
  }
  await loadSegments();
  await loadRepairCandidates();
}

$("btn-query").addEventListener("click", doQuery);
$("btn-lookup").addEventListener("click", lookupRecord);
$("btn-submit").addEventListener("click", submitCorrect);
$("btn-repair").addEventListener("click", doRepair);
$("btn-refresh-repair").addEventListener("click", loadRepairCandidates);
$("btn-cancel").addEventListener("click", () => {
  $("correct-preview").classList.remove("show");
  showMsg($("correct-msg"), "已暂停提交，可先试查。重新点击“读取当前值”可再次进入。", "warn");
});

loadSegments();
loadRepairCandidates();
