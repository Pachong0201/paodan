(function () {
  const toastEl = document.getElementById('toast');
  let toastTimer = null;

  function showToast(text, kind) {
    if (!toastEl) return;
    toastEl.textContent = text;
    toastEl.className = 'toast is-show' + (kind ? ' is-' + kind : '');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.classList.remove('is-show');
    }, 2800);
  }

  // ---------- Step 1: Drag-and-drop multi upload ----------
  const importForm = document.querySelector('.import-form');
  const fileInput = document.getElementById('import-files-input');
  const dropzone = document.getElementById('import-dropzone');
  const previewBox = document.getElementById('selected-files-box');
  const previewSummary = document.getElementById('selected-files-summary');
  const previewList = document.getElementById('selected-file-list');

  function formatSize(bytes) {
    if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
    if (bytes >= 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return bytes + ' B';
  }

  function renderSelectedFiles() {
    if (!fileInput || !previewBox || !previewSummary || !previewList) return;
    const files = fileInput.files ? Array.from(fileInput.files) : [];
    if (!files.length) {
      previewBox.hidden = true;
      previewList.replaceChildren();
      return;
    }
    let total = 0;
    previewList.replaceChildren();
    files.slice(0, 12).forEach(function (f) {
      total += f.size || 0;
      const li = document.createElement('li');
      li.textContent = f.name + '（' + formatSize(f.size || 0) + '）';
      previewList.appendChild(li);
    });
    if (files.length > 12) {
      files.slice(12).forEach(function (f) { total += f.size || 0; });
      const li = document.createElement('li');
      li.textContent = '以及另外 ' + (files.length - 12) + ' 个文件…';
      previewList.appendChild(li);
    }
    previewSummary.textContent = '已选择 ' + files.length + ' 个文件，合计约 ' + formatSize(total);
    previewBox.hidden = false;
  }

  if (fileInput) {
    fileInput.addEventListener('change', renderSelectedFiles);
  }

  if (dropzone && fileInput) {
    ['dragenter', 'dragover'].forEach(function (evtName) {
      dropzone.addEventListener(evtName, function (e) {
        e.preventDefault();
        dropzone.classList.add('is-dragover');
      });
    });
    ['dragleave', 'drop'].forEach(function (evtName) {
      dropzone.addEventListener(evtName, function (e) {
        e.preventDefault();
        dropzone.classList.remove('is-dragover');
      });
    });
    dropzone.addEventListener('drop', function (e) {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        try {
          fileInput.files = e.dataTransfer.files;
          renderSelectedFiles();
        } catch (err) {
          showToast('当前浏览器不支持直接拖入，请点击选择文件', 'error');
        }
      }
    });
  }

  if (importForm) {
    importForm.addEventListener('submit', function (e) {
      const input = importForm.querySelector('input[type="file"]');
      const status = document.getElementById('import-status');
      const submitter = e.submitter || importForm.querySelector('button[type="submit"]');
      if (input && (!input.files || input.files.length === 0)) {
        e.preventDefault();
        if (status) {
          status.textContent = '请先选择至少一个 .eml 或 .zip 文件。';
          status.className = 'import-error';
        }
        return;
      }
      const count = input && input.files ? input.files.length : 0;
      let totalBytes = 0;
      if (input && input.files) {
        for (const f of input.files) totalBytes += f.size || 0;
      }
      if (status) {
        status.className = 'notice';
        status.textContent = '正在上传并处理 ' + count + ' 个文件（约 ' + formatSize(totalBytes) + '），大压缩包需要一些时间，请勿关闭页面…';
      }
      const allBtns = importForm.querySelectorAll('button[type="submit"]');
      const labelText = submitter && submitter.dataset.submitLabel ? submitter.dataset.submitLabel : '上传中…';
      // 延后禁用按钮，确保被点击按钮的 name/value（如 auto_start=1）随表单正常提交。
      setTimeout(function () {
        allBtns.forEach(function (b) { b.disabled = true; });
        if (submitter) submitter.textContent = labelText;
      }, 0);
    });
  }

  // ---------- Step 3: Detail & Reader review forms ----------
  function bindReviewForm(formId, msgId) {
    const form = document.getElementById(formId);
    if (!form) return;
    form.addEventListener('submit', async function (e) {
      e.preventDefault();
      const emailId = form.dataset.emailId;
      const fd = new FormData(form);
      const msg = document.getElementById(msgId);
      try {
        const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/review', {
          method: 'POST',
          body: fd,
        });
        if (res.ok) {
          if (msg) msg.textContent = '已保存';
          showToast('复核结果已保存', 'ok');
        } else {
          if (msg) msg.textContent = '保存失败';
          showToast('保存失败，请重试', 'error');
        }
      } catch (err) {
        if (msg) msg.textContent = '保存失败';
        showToast('网络异常，保存失败', 'error');
      }
    });
  }

  bindReviewForm('review-form', 'review-saved');
  bindReviewForm('reader-review-form', 'reader-review-saved');

  // ---------- Step 3: Inline quick review buttons on /leads ----------
  const leadContainer = document.querySelector('.lead-card-list');
  const sharedCsrf = leadContainer ? (leadContainer.dataset.csrfToken || '') : '';
  document.querySelectorAll('.quick-review-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      const emailId = btn.dataset.emailId;
      const statusVal = btn.dataset.status;
      const noteVal = btn.dataset.note || '';
      if (!emailId || !statusVal || !sharedCsrf) return;
      const fd = new FormData();
      fd.append('status', statusVal);
      fd.append('editor_note', noteVal);
      fd.append('csrf_token', sharedCsrf);
      btn.disabled = true;
      try {
        const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/review', {
          method: 'POST',
          body: fd,
        });
        if (!res.ok) {
          showToast('操作失败，请重试', 'error');
          btn.disabled = false;
          return;
        }
        const data = await res.json();
        const card = btn.closest('[data-email-card]');
        if (card) {
          const badge = card.querySelector('[data-review-badge]');
          if (badge) {
            badge.textContent = data.review_status_label || statusVal;
            badge.className = 'badge review-' + statusVal.toLowerCase();
          }
          card.classList.remove('is-approved', 'is-rejected');
          if (statusVal === 'PRIORITY' || statusVal === 'VERIFIED') {
            card.classList.add('is-approved');
            showToast('已通过复核，可前往第 4 步公开性审查', 'ok');
          } else if (statusVal === 'FALSE_POSITIVE' || statusVal === 'LOW_VALUE') {
            card.classList.add('is-rejected');
            showToast('已标记为淘汰 / 误报', 'ok');
          } else {
            showToast('已更新复核状态：' + (data.review_status_label || statusVal), 'ok');
          }
        }
      } catch (err) {
        showToast('请求失败，请重试', 'error');
      } finally {
        btn.disabled = false;
      }
    });
  });

  // ---------- Step 4: Copy safe search query ----------
  function fallbackCopy(text) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', 'readonly');
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
    document.body.removeChild(ta);
    return ok;
  }

  document.querySelectorAll('.copy-query-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      const q = btn.dataset.query || '';
      if (!q) return;
      let copied = false;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(q);
          copied = true;
        } catch (err) {
          copied = fallbackCopy(q);
        }
      } else {
        copied = fallbackCopy(q);
      }
      if (copied) {
        const oldText = btn.textContent;
        btn.textContent = '已复制';
        showToast('已复制安全检索词', 'ok');
        setTimeout(function () { btn.textContent = oldText; }, 1600);
      } else {
        showToast('复制失败，请手动选中复制', 'error');
      }
    });
  });

  // ---------- Step 4: Public disclosure decision buttons ----------
  document.querySelectorAll('.disclosure-form').forEach(function (dform) {
    const emailId = dform.dataset.emailId;
    const msgEl = dform.querySelector('[data-disclosure-msg]');
    const noteEl = dform.querySelector('textarea[name="public_evidence_note"]');
    const csrfEl = dform.querySelector('input[name="csrf_token"]');
    const card = dform.closest('[data-disclosure-card]');
    const badgeEl = (card || dform).querySelector('[data-public-badge]');

    dform.querySelectorAll('.disclosure-decision-btn').forEach(function (btn) {
      btn.addEventListener('click', async function () {
        const pubStatus = btn.dataset.publicStatus;
        if (!emailId || !pubStatus) return;
        const fd = new FormData();
        fd.append('public_status', pubStatus);
        fd.append('public_evidence_note', noteEl ? noteEl.value : '');
        fd.append('csrf_token', csrfEl ? csrfEl.value : '');
        btn.disabled = true;
        try {
          const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/disclosure', {
            method: 'POST',
            body: fd,
          });
          if (!res.ok) {
            if (msgEl) msgEl.textContent = '保存失败';
            showToast('公开性状态保存失败', 'error');
            return;
          }
          const data = await res.json();
          if (badgeEl) {
            badgeEl.textContent = data.public_status_label || pubStatus;
            badgeEl.className = 'badge pub-' + pubStatus.toLowerCase();
          }
          if (card) {
            card.classList.remove('status-unchecked', 'status-unpublic', 'status-partial_new', 'status-public_old');
            card.classList.add('status-' + pubStatus.toLowerCase());
          }
          if (msgEl) msgEl.textContent = '已保存：' + (data.public_status_label || pubStatus);
          showToast('已标记为：' + (data.public_status_label || pubStatus), 'ok');
        } catch (err) {
          if (msgEl) msgEl.textContent = '保存失败';
          showToast('网络异常，保存失败', 'error');
        } finally {
          btn.disabled = false;
        }
      });
    });
  });

  // ---------- Step 5: Export selection checkboxes ----------
  const selectAll = document.getElementById('export-select-all');
  const exportBoxes = Array.from(document.querySelectorAll('.export-item-checkbox'));
  const exportCount = document.getElementById('export-selected-count');
  const exportBtn = document.getElementById('export-submit-btn');

  function syncExportState() {
    if (!exportBoxes.length) return;
    const checked = exportBoxes.filter(function (b) { return b.checked; }).length;
    if (exportCount) exportCount.textContent = String(checked);
    if (exportBtn) exportBtn.disabled = checked === 0;
    if (selectAll) selectAll.checked = checked === exportBoxes.length;
  }

  if (selectAll && exportBoxes.length) {
    selectAll.addEventListener('change', function () {
      exportBoxes.forEach(function (b) { b.checked = selectAll.checked; });
      syncExportState();
    });
    exportBoxes.forEach(function (b) {
      b.addEventListener('change', syncExportState);
    });
    syncExportState();
  }

  // ---------- Sensitive Reader: Source reveal on demand ----------
  const reveal = document.getElementById('reveal-source');
  if (reveal) {
    reveal.addEventListener('click', async function () {
      const emailId = reveal.dataset.emailId;
      const box = document.getElementById('source-box');
      try {
        const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/reader/source');
        if (!res.ok) {
          box.textContent = '无来源信息';
          return;
        }
        const data = await res.json();
        const pre = document.createElement('pre');
        pre.className = 'raw-body';
        pre.textContent = data.sender || '无来源信息';
        box.replaceChildren(pre);
      } catch (err) {
        box.textContent = '无来源信息';
      }
    });
  }

  // ---------- Step 2: Job progress polling ----------
  const progress = document.querySelector('.job-progress');
  if (progress && progress.dataset.jobId) {
    const jobId = progress.dataset.jobId;
    const timer = setInterval(async function () {
      try {
        const res = await fetch('/jobs/' + encodeURIComponent(jobId) + '/status');
        if (!res.ok) return;
        const data = await res.json();
        const set = function (sel, val) {
          const el = progress.querySelector(sel);
          if (el) el.textContent = val;
        };
        set('[data-field="processed"]', data.processed_count);
        set('[data-field="total"]', data.total_count);
        set('[data-field="s"]', data.s_count);
        set('[data-field="a"]', data.a_count);
        set('[data-field="b"]', data.b_count);
        set('[data-field="failed"]', data.failed_count);
        set('[data-field="filename"]', data.current_filename || '');
        const total = Number(data.total_count || 0);
        const done = Number(data.processed_count || 0);
        const pct = total ? Math.round(done / total * 100) : 0;
        const bar = progress.querySelector('[data-field="bar"]');
        if (bar) bar.style.width = pct + '%';
        if (['COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED'].includes(data.status)) {
          clearInterval(timer);
          window.location.reload();
        }
      } catch (err) {}
    }, 1500);
  }
})();
