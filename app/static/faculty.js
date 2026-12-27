"use strict";

// NETLAB faculty viewer. All evidence is fetched from the server with the
// faculty key; nothing is reconstructed from browser state.

(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const state = { examId: "", key: "", records: [] };
  let pdfUrl = null;

  function msg(text, bad = false) {
    const el = $("facMsg");
    el.textContent = text || "";
    el.style.color = bad ? "#a83232" : "#63748f";
  }

  async function request(path, { method = "GET", body = null, binary = false } = {}) {
    const res = await fetch("/api/exam/faculty" + path, {
      method,
      headers: {
        "Content-Type": "application/json",
        "X-Faculty-Key": state.key,
      },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(typeof err.detail === "string" ? err.detail : JSON.stringify(err.detail));
    }
    return binary ? res : res.json();
  }

  function download(blob, name) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }

  async function load() {
    state.examId = $("facExamId").value.trim();
    state.key = $("facKey").value;
    if (!state.examId || !state.key) { msg("Examination ID and faculty key are required.", true); return; }
    msg("Loading submissions…");
    try {
      const res = await request(`/exams/${encodeURIComponent(state.examId)}/submissions`);
      state.records = res.submissions || [];
      render();
      msg(`${state.records.length} finalized question submission(s).`);
    } catch (e) { msg(e.message, true); }
  }

  function render() {
    const rows = $("facRows");
    if (!state.records.length) {
      rows.innerHTML = '<tr><td colspan="6" class="muted">No submissions found.</td></tr>';
      return;
    }
    rows.innerHTML = state.records.map((r, i) => `<tr>
      <td><b>${esc(r.studentName || r.studentId)}</b><br><span class="muted">${esc(r.studentId)}</span></td>
      <td>${esc(r.questionTitle || r.questionId)}<br><span class="muted">${esc(r.questionId)}</span></td>
      <td>v${esc(r.version)}</td>
      <td>${esc(r.submittedAt)}</td>
      <td><code>${esc((r.integrity || {}).evidenceSha256 || (r.pdfSha256 || "").slice(0, 16))}</code></td>
      <td><div class="faculty-actions">
        <button class="btn" data-i="${i}" data-act="pdf">PDF</button>
        <button class="btn" data-i="${i}" data-act="detail">View evidence</button>
        <button class="btn" data-i="${i}" data-act="topology">Topology</button>
        <button class="btn" data-i="${i}" data-act="zip">ZIP</button>
      </div></td></tr>`).join("");
    rows.querySelectorAll("button[data-act]").forEach((b) => {
      b.addEventListener("click", () => action(b.dataset.act, state.records[Number(b.dataset.i)]));
    });
  }

  function base(r) {
    return `/exams/${encodeURIComponent(state.examId)}/students/${encodeURIComponent(r.studentId)}/questions/${encodeURIComponent(r.questionId)}`;
  }

  async function action(act, r) {
    try {
      if (act === "pdf") {
        const res = await request(base(r) + "/pdf", { binary: true });
        if (pdfUrl) URL.revokeObjectURL(pdfUrl);
        pdfUrl = URL.createObjectURL(await res.blob());
        const frame = $("facPdf");
        frame.hidden = false;
        frame.src = pdfUrl;
        $("facDetailCard").classList.remove("hidden");
      } else if (act === "topology") {
        const res = await request(base(r) + "/topology", { binary: true });
        download(await res.blob(), `${r.studentId}_${r.questionId}.netlab.json`);
      } else if (act === "zip") {
        const res = await request(`/exams/${encodeURIComponent(state.examId)}/package?student_id=${encodeURIComponent(r.studentId)}`, { binary: true });
        download(await res.blob(), `netlab_${state.examId}_${r.studentId}.zip`);
      } else {
        const [detail, shot, commands, verify] = await Promise.all([
          request(base(r)),
          request(base(r) + "/screenshot", { binary: true }),
          request(base(r) + "/commands"),
          request(base(r) + "/verify", { method: "POST", body: {} }),
        ]);
        $("facDetailCard").classList.remove("hidden");
        $("facDetailTitle").textContent = `${r.studentName || r.studentId} · ${r.questionTitle || r.questionId} · v${r.version}`;
        const lines = [];
        for (const [name, h] of Object.entries(commands.commandHistories || {})) {
          lines.push(`=== ${h.historyName || name + "_Command_History"} (${h.deviceKind || "device"}) ===`);
          for (const c of h.commands || []) {
            lines.push(`${c.timestamp}  ${c.command}`);
            if (c.output) lines.push(String(c.output).split("\n").map((l) => "    " + l).join("\n"));
          }
          lines.push("");
        }
        $("facCommands").innerHTML = `<pre>${esc(lines.join("\n") || "No commands recorded.")}</pre>`;
        $("facShot").src = URL.createObjectURL(await shot.blob());
        $("facVerify").innerHTML = verify.valid
          ? '<span class="badge">Integrity verified · SHA-256 OK</span>'
          : `<span class="badge bad">Integrity check failed: ${esc(Object.keys(verify.checks || {}).filter((k) => !verify.checks[k]).join(", "))}</span>`;
      }
      msg("Done.");
    } catch (e) { msg(e.message, true); }
  }

  async function exportAll() {
    const sid = $("facZipStudent").value.trim();
    if (!sid) { msg("Enter a student ID for the ZIP export.", true); return; }
    try {
      const res = await request(`/exams/${encodeURIComponent(state.examId)}/package?student_id=${encodeURIComponent(sid)}`, { binary: true });
      download(await res.blob(), `netlab_${state.examId}_${sid}.zip`);
      msg("Complete submission ZIP downloaded.");
    } catch (e) { msg(e.message, true); }
  }

  $("facLoad").addEventListener("click", load);
  $("facExportAll").addEventListener("click", exportAll);
})();
