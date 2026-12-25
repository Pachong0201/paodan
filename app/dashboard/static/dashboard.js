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
    const progressBox = document.getElementById('import-progress-box');
    const progressPhase = document.getElementById('import-progress-phase');
    const progressPct = document.getElementById('import-progress-pct');
    const progressFill = document.getElementById('import-progress-fill');
    const progressDetail = document.getElementById('import-progress-detail');
    const cancelBtn = document.getElementById('import-cancel-btn');
    let activeXhr = null;

    function formatEta(seconds) {
      if (!isFinite(seconds) || seconds <= 0) return '计算中…';
      if (seconds < 60) return Math.ceil(seconds) + ' 秒';
      const mins = Math.floor(seconds / 60);
      const secs = Math.ceil(seconds % 60);
      return mins + ' 分 ' + secs + ' 秒';
    }

    function resetUploadButtons(allBtns, submitter) {
      allBtns.forEach(function (b) {
        b.disabled = false;
        if (b.dataset.origLabel) b.textContent = b.dataset.origLabel;
      });
      if (submitter && submitter.dataset.origLabel) {
        submitter.textContent = submitter.dataset.origLabel;
      }
      if (cancelBtn) cancelBtn.disabled = false;
    }

    if (cancelBtn) {
      cancelBtn.addEventListener('click', function () {
        if (activeXhr) {
          activeXhr.abort();
        }
      });
    }

    importForm.addEventListener('submit', function (e) {
      e.preventDefault();
      const input = importForm.querySelector('input[type="file"]');
      const status = document.getElementById('import-status');
      const submitter = e.submitter || importForm.querySelector('button[type="submit"]');
      const allBtns = Array.from(importForm.querySelectorAll('button[type="submit"]'));
      if (input && (!input.files || input.files.length === 0)) {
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

      const fd = new FormData(importForm);
      if (submitter && submitter.name) {
        fd.set(submitter.name, submitter.value || '');
      }

      allBtns.forEach(function (b) {
        if (!b.dataset.origLabel) b.dataset.origLabel = b.textContent;
        b.disabled = true;
      });
      if (submitter && submitter.dataset.submitLabel) {
        submitter.textContent = submitter.dataset.submitLabel;
      }
      if (status) {
        status.className = 'hint';
        status.textContent = '';
      }
      if (progressBox) progressBox.hidden = false;
      if (progressPhase) progressPhase.textContent = '正在上传 ' + count + ' 个文件…';
      if (progressPct) progressPct.textContent = '0%';
      if (progressFill) {
        progressFill.style.width = '0%';
        progressFill.classList.remove('is-indeterminate');
      }
      if (progressDetail) {
        progressDetail.textContent = '0 MB / ' + formatSize(totalBytes);
      }

      const xhr = new XMLHttpRequest();
      activeXhr = xhr;
      const startedAt = Date.now();
      xhr.open('POST', importForm.getAttribute('action') || '/import', true);

      xhr.upload.addEventListener('progress', function (evt) {
        const total = evt.lengthComputable && evt.total > 0 ? evt.total : totalBytes;
        const loaded = evt.loaded || 0;
        const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0;
        const elapsed = Math.max(0.2, (Date.now() - startedAt) / 1000);
        const speed = loaded / elapsed;
        const remain = speed > 0 && total > loaded ? (total - loaded) / speed : 0;

        if (progressPct) progressPct.textContent = pct + '%';
        if (progressFill) progressFill.style.width = pct + '%';
        if (loaded >= total && total > 0) {
          if (progressPhase) progressPhase.textContent = '上传完成，服务器正在解压、SHA256 去重与入库…';
          if (progressFill) progressFill.classList.add('is-indeterminate');
          if (progressDetail) progressDetail.textContent = '已传完 ' + formatSize(total) + '，大压缩包解压可能需要数十秒，请勿关闭页面';
          if (cancelBtn) cancelBtn.disabled = true;
        } else {
          if (progressDetail) {
            progressDetail.textContent =
              formatSize(loaded) + ' / ' + formatSize(total) +
              ' · ' + formatSize(speed) + '/s · 预计剩余 ' + formatEta(remain);
          }
        }
      });

      xhr.addEventListener('load', function () {
        activeXhr = null;
        if (xhr.status >= 200 && xhr.status < 300) {
          if (progressPhase) progressPhase.textContent = '处理完成，正在刷新结果…';
          if (progressPct) progressPct.textContent = '100%';
          if (progressFill) {
            progressFill.classList.remove('is-indeterminate');
            progressFill.style.width = '100%';
          }
          const finalUrl = xhr.responseURL || '';
          if (finalUrl && new URL(finalUrl, window.location.href).pathname !== window.location.pathname) {
            window.location.href = finalUrl;
            return;
          }
          document.open();
          document.write(xhr.responseText);
          document.close();
          return;
        }
        resetUploadButtons(allBtns, submitter);
        if (progressFill) progressFill.classList.remove('is-indeterminate');
        if (progressPhase) progressPhase.textContent = '上传失败（HTTP ' + xhr.status + '）';
        let errText = '上传失败，请重试。';
        if (xhr.status === 413) {
          errText = '文件超过当前上传上限（单次最多 2048 MB / 单封邮件 100 MB），请拆分压缩包后再试。';
        } else if (xhr.status === 400) {
          errText = '文件格式或压缩包校验未通过，请确认仅上传 .zip 或 .eml 文件。';
        }
        if (progressDetail) progressDetail.textContent = errText;
        if (status) {
          status.className = 'import-error';
          status.textContent = errText;
        }
        showToast(errText, 'error');
      });

      xhr.addEventListener('error', function () {
        activeXhr = null;
        resetUploadButtons(allBtns, submitter);
        if (progressFill) progressFill.classList.remove('is-indeterminate');
        if (progressPhase) progressPhase.textContent = '网络中断，上传失败';
        if (progressDetail) progressDetail.textContent = '请确认本地操作台窗口仍在运行后重试。';
        showToast('网络异常，上传失败', 'error');
      });

      xhr.addEventListener('abort', function () {
        activeXhr = null;
        resetUploadButtons(allBtns, submitter);
        if (progressFill) {
          progressFill.classList.remove('is-indeterminate');
          progressFill.style.width = '0%';
        }
        if (progressPct) progressPct.textContent = '0%';
        if (progressPhase) progressPhase.textContent = '已取消上传';
        if (progressDetail) progressDetail.textContent = '你可以重新选择文件后再上传。';
        showToast('已取消上传', 'ok');
      });

      xhr.send(fd);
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
      const cardEl = btn.closest('[data-email-card]');
      const reasonEl = cardEl ? cardEl.querySelector('[data-reason-select]') : null;
      const reasonVal = reasonEl ? reasonEl.value : '';
      const fd = new FormData();
      fd.append('status', statusVal);
      fd.append('editor_note', noteVal);
      if (reasonVal) fd.append('reason_tag', reasonVal);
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

    // AI single disclosure check
    const aiBtn = dform.querySelector('.ai-disclosure-btn');
    const aiBox = (card || dform).querySelector('[data-ai-box]');
    const aiBadge = (card || dform).querySelector('[data-ai-status-badge]');
    const aiMeta = (card || dform).querySelector('[data-ai-meta]');
    const aiNote = (card || dform).querySelector('[data-ai-note]');
    const aiAdopt = (card || dform).querySelector('.ai-adopt-btn');

    function renderAiResult(data) {
      if (aiBox) aiBox.hidden = false;
      if (aiBadge) {
        aiBadge.textContent = data.ai_disclosure_status_label || data.ai_disclosure_status || '';
        aiBadge.className = 'badge pub-' + String(data.ai_disclosure_status || 'unchecked').toLowerCase();
      }
      if (aiMeta) {
        const ts = String(data.ai_disclosure_at || '').slice(0, 19).replace('T', ' ');
        aiMeta.textContent = '模型：' + (data.ai_disclosure_model || '') + (ts ? ' · ' + ts : '');
      }
      if (aiNote) aiNote.textContent = data.ai_disclosure_note || '';
      if (aiAdopt) aiAdopt.dataset.aiStatus = data.ai_disclosure_status || '';
    }

    if (aiBtn) {
      aiBtn.addEventListener('click', async function () {
        if (aiBtn.dataset.disabledReason) {
          showToast(aiBtn.dataset.disabledReason, 'error');
          return;
        }
        const fd = new FormData();
        fd.append('csrf_token', csrfEl ? csrfEl.value : '');
        const oldText = aiBtn.textContent;
        aiBtn.disabled = true;
        aiBtn.textContent = 'AI 复核中…';
        try {
          const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/disclosure/ai-check', {
            method: 'POST',
            body: fd,
          });
          const data = await res.json().catch(function () { return {}; });
          if (!res.ok) {
            showToast(data.detail || 'AI 公开性复核失败', 'error');
            return;
          }
          renderAiResult(data);
          showToast('AI 建议：' + (data.ai_disclosure_status_label || data.ai_disclosure_status), 'ok');
        } catch (err) {
          showToast('网络异常，AI 复核失败', 'error');
        } finally {
          aiBtn.disabled = false;
          aiBtn.textContent = oldText;
        }
      });
    }

    if (aiAdopt) {
      aiAdopt.addEventListener('click', function () {
        const suggested = aiAdopt.dataset.aiStatus || '';
        if (!suggested) return;
        if (noteEl && aiNote && aiNote.textContent) {
          noteEl.value = aiNote.textContent;
        }
        const targetBtn = dform.querySelector('.disclosure-decision-btn[data-public-status="' + suggested + '"]');
        if (targetBtn) targetBtn.click();
      });
    }
  });

  // ---------- Step 4: Batch AI disclosure check ----------
  const aiBatchBtn = document.getElementById('ai-disclosure-batch-btn');
  if (aiBatchBtn) {
    aiBatchBtn.addEventListener('click', async function () {
      if (aiBatchBtn.dataset.disabledReason) {
        showToast(aiBatchBtn.dataset.disabledReason, 'error');
        return;
      }
      const fd = new FormData();
      fd.append('csrf_token', aiBatchBtn.dataset.csrfToken || '');
      fd.append('limit', '20');
      const oldText = aiBatchBtn.textContent;
      aiBatchBtn.disabled = true;
      aiBatchBtn.textContent = 'AI 批量复核中…';
      try {
        const res = await fetch('/disclosure/ai-check-batch', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '批量 AI 复核失败', 'error');
          return;
        }
        if ((data.checked || 0) > 0) {
          showToast('已完成 ' + data.checked + ' 封 AI 公开性复核，正在刷新…', 'ok');
          setTimeout(function () { window.location.reload(); }, 600);
        } else {
          const msg = (data.errors && data.errors[0] && data.errors[0].error) || '没有可复核的待查邮件';
          showToast(msg, 'error');
        }
      } catch (err) {
        showToast('网络异常，批量复核失败', 'error');
      } finally {
        aiBatchBtn.disabled = false;
        aiBatchBtn.textContent = oldText;
      }
    });
  }

  // ---------- Feedback samples edit/delete ----------
  document.querySelectorAll('.feedback-edit-form').forEach(function (fform) {
    const emailId = fform.dataset.emailId;
    const msgEl = fform.querySelector('[data-feedback-msg]');
    fform.addEventListener('submit', async function (e) {
      e.preventDefault();
      const fd = new FormData(fform);
      try {
        const res = await fetch('/feedback/' + encodeURIComponent(emailId), {
          method: 'POST',
          body: fd,
        });
        if (!res.ok) {
          if (msgEl) msgEl.textContent = '保存失败';
          showToast('保存归因失败', 'error');
          return;
        }
        if (msgEl) msgEl.textContent = '已保存归因';
        showToast('误判归因已保存', 'ok');
      } catch (err) {
        if (msgEl) msgEl.textContent = '保存失败';
        showToast('网络异常，保存失败', 'error');
      }
    });
  });

  document.querySelectorAll('.feedback-delete-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      const emailId = btn.dataset.emailId;
      const card = btn.closest('[data-feedback-card]');
      const form = btn.closest('.feedback-edit-form');
      const csrfEl = form ? form.querySelector('input[name="csrf_token"]') : null;
      if (!emailId || !csrfEl) return;
      const fd = new FormData();
      fd.append('csrf_token', csrfEl.value);
      btn.disabled = true;
      try {
        const res = await fetch('/feedback/' + encodeURIComponent(emailId) + '/delete', {
          method: 'POST',
          body: fd,
        });
        if (res.ok && card) {
          card.remove();
          showToast('已移除该误判样本', 'ok');
        } else {
          showToast('移除失败', 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showToast('网络异常，移除失败', 'error');
        btn.disabled = false;
      }
    });
  });

  // ---------- Exposure plans: copy & AI tailoring ----------
  document.querySelectorAll('.copy-exposure-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      const txt = btn.dataset.exposureText || '';
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        showToast('曝光方案摘要已复制', 'ok');
      } catch (err) {
        const ta = document.createElement('textarea');
        ta.value = txt;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        const ok = document.execCommand('copy');
        document.body.removeChild(ta);
        showToast(ok ? '曝光方案摘要已复制' : '复制失败，请手动复制', ok ? 'ok' : 'error');
      }
    });
  });

  const exposureList = document.querySelector('.disclosure-list[data-csrf-token]');
  const exposureCsrf = exposureList ? (exposureList.dataset.csrfToken || '') : '';
  const hotspotInput = document.getElementById('exposure-hotspot-input');

  function renderAiExposureDom(container, data) {
    if (!container) return;
    container.replaceChildren();
    const rows = [
      ['建议发布窗口：', data.timing_window],
      ['当下社会热点与舆论动向研判：', data.opinion_assessment],
      ['热点借势切角：', data.hotspot_hook],
      ['备选标题切角：', Array.isArray(data.headlines) ? data.headlines.join(' ／ ') : ''],
      ['高敏感人群：', Array.isArray(data.sensitive_audiences) ? data.sensitive_audiences.join('；') : ''],
      ['推荐曝光途径：', Array.isArray(data.channels) ? data.channels.join('；') : ''],
      ['推荐曝光形式：', Array.isArray(data.formats) ? data.formats.join('；') : ''],
      ['三步执行节奏：', data.action_plan],
      ['舆论反噬与合规对冲：', data.risk_mitigation, 'exposure-risk'],
    ];
    rows.forEach(function (entry) {
      const label = entry[0];
      const val = entry[1];
      const cls = entry[2] || '';
      if (!val) return;
      const p = document.createElement('p');
      if (cls) p.className = cls;
      const strong = document.createElement('strong');
      strong.textContent = label;
      p.appendChild(strong);
      p.appendChild(document.createTextNode(String(val)));
      container.appendChild(p);
    });
  }

  document.querySelectorAll('.ai-exposure-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      if (btn.dataset.disabledReason) {
        showToast(btn.dataset.disabledReason, 'error');
        return;
      }
      const emailId = btn.dataset.emailId;
      const card = btn.closest('[data-exposure-card]');
      const box = card ? card.querySelector('[data-ai-exposure-box]') : null;
      const badgeEl = card ? card.querySelector('[data-ai-timing-badge]') : null;
      const modelEl = card ? card.querySelector('[data-ai-exposure-model]') : null;
      const contentEl = card ? card.querySelector('[data-ai-exposure-content]') : null;
      if (!emailId) return;
      const fd = new FormData();
      fd.append('csrf_token', exposureCsrf);
      fd.append('hotspot_context', hotspotInput ? hotspotInput.value : '');
      btn.disabled = true;
      btn.textContent = 'AI 结合热点评估中…';
      try {
        const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/exposure/ai', {
          method: 'POST',
          body: fd,
        });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || 'AI 生成曝光方案失败', 'error');
          btn.textContent = '调用 AI 综合评估（时机·热点·渠道）';
          return;
        }
        if (box) box.hidden = false;
        if (badgeEl) {
          badgeEl.textContent = data.timing_label || data.timing_verdict || '';
          badgeEl.className = 'badge timing-' + String(data.timing_verdict || 'immediate').toLowerCase();
        }
        if (modelEl) {
          const ts = String(data.ai_at || '').slice(0, 19).replace('T', ' ');
          modelEl.textContent = '模型：' + (data.model || '') + (ts ? ' · ' + ts : '');
        }
        renderAiExposureDom(contentEl, data);
        btn.textContent = '重新用 AI 综合评估';
        showToast('AI 综合曝光方案已生成并保存', 'ok');
      } catch (err) {
        showToast('网络异常，生成失败', 'error');
        btn.textContent = '调用 AI 综合评估（时机·热点·渠道）';
      } finally {
        btn.disabled = false;
      }
    });
  });

  const aiExposureBatchBtn = document.getElementById('ai-exposure-batch-btn');
  if (aiExposureBatchBtn) {
    aiExposureBatchBtn.addEventListener('click', async function () {
      if (aiExposureBatchBtn.dataset.disabledReason) {
        showToast(aiExposureBatchBtn.dataset.disabledReason, 'error');
        return;
      }
      const forceBox = document.getElementById('ai-exposure-force');
      const fd = new FormData();
      fd.append('csrf_token', aiExposureBatchBtn.dataset.csrfToken || exposureCsrf);
      fd.append('scope', aiExposureBatchBtn.dataset.scope || 'RECOMMENDED');
      fd.append('profile', aiExposureBatchBtn.dataset.profile || 'ALL');
      fd.append('hotspot_context', hotspotInput ? hotspotInput.value : '');
      fd.append('force', forceBox && forceBox.checked ? '1' : '');
      fd.append('limit', '10');
      const oldText = aiExposureBatchBtn.textContent;
      aiExposureBatchBtn.disabled = true;
      aiExposureBatchBtn.textContent = 'AI 批量评估中…';
      try {
        const res = await fetch('/exposure/ai-batch', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '批量 AI 评估失败', 'error');
          return;
        }
        if ((data.generated || 0) > 0) {
          showToast('已完成 ' + data.generated + ' 篇 AI 曝光方案评估，正在刷新…', 'ok');
          setTimeout(function () { window.location.reload(); }, 600);
        } else {
          const msg = (data.errors && data.errors[0] && data.errors[0].error) || '当前列表均已评估，如需重评请勾选「含已有方案全部重评」';
          showToast(msg, 'error');
        }
      } catch (err) {
        showToast('网络异常，批量评估失败', 'error');
      } finally {
        aiExposureBatchBtn.disabled = false;
        aiExposureBatchBtn.textContent = oldText;
      }
    });
  }

  // ---------- RackNerd News Bridge: test, disclosure search, hotspot sync ----------
  const nbTestBtn = document.getElementById('news-bridge-test-btn');
  if (nbTestBtn) {
    nbTestBtn.addEventListener('click', async function () {
      const form = document.getElementById('news-bridge-form');
      const urlEl = document.getElementById('news-bridge-url');
      const tokenEl = document.getElementById('news-bridge-token');
      const msgEl = document.getElementById('news-bridge-test-msg');
      const csrfEl = form ? form.querySelector('input[name="csrf_token"]') : null;
      const fd = new FormData();
      fd.append('csrf_token', csrfEl ? csrfEl.value : '');
      fd.append('base_url', urlEl ? urlEl.value : '');
      fd.append('token', tokenEl ? tokenEl.value : '');
      const oldText = nbTestBtn.textContent;
      nbTestBtn.disabled = true;
      nbTestBtn.textContent = '连接测试中…';
      try {
        const res = await fetch('/settings/news-bridge/test', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          if (msgEl) msgEl.textContent = '连接失败：' + (data.detail || ('HTTP ' + res.status));
          showToast(data.detail || '新闻库连接测试失败', 'error');
          return;
        }
        const latest = data.latest_published_at ? (' · 最新入库 ' + String(data.latest_published_at).slice(0, 19)) : '';
        const modeTag = data.schema_mode === 'tw_news_monitor' ? ' [tw-news-monitor 原生模式]' : '';
        const extra = (data.total_article_texts ? (' · 正文 ' + data.total_article_texts + ' 篇') : '')
          + (data.total_social_posts ? (' · 政界/KOL社群 ' + data.total_social_posts + ' 条') : '');
        const text = '连接成功' + modeTag + '：表 ' + (data.table || '') + ' 共 ' + (data.total_articles || 0) + ' 条新闻' + extra + latest;
        if (msgEl) msgEl.textContent = text;
        showToast(text, 'ok');
      } catch (err) {
        if (msgEl) msgEl.textContent = '网络异常，无法连接新闻库';
        showToast('网络异常，连接测试失败', 'error');
      } finally {
        nbTestBtn.disabled = false;
        nbTestBtn.textContent = oldText;
      }
    });
  }

  function renderNewsHits(cardEl, data) {
    if (!cardEl) return;
    const box = cardEl.querySelector('[data-news-hits-box]');
    const meta = cardEl.querySelector('[data-news-hits-meta]');
    const list = cardEl.querySelector('[data-news-hits-list]');
    if (!box || !list) return;
    box.hidden = false;
    const articles = Array.isArray(data.articles) ? data.articles : [];
    if (meta) {
      meta.textContent = '检索词「' + (data.query || '') + '」· 近 ' + (data.days || 90) + ' 天命中 ' + (data.total_hits || articles.length) + ' 篇';
    }
    list.replaceChildren();
    if (!articles.length) {
      const li = document.createElement('li');
      li.textContent = '未在 RackNerd 新闻库检索到高度匹配报道（倾向未公开）。';
      list.appendChild(li);
      return;
    }
    articles.forEach(function (art) {
      const li = document.createElement('li');
      const prefix = '[' + String(art.published_at || '日期未知').slice(0, 16) + (art.source ? ' · ' + art.source : '') + '] ';
      li.appendChild(document.createTextNode(prefix));
      let safeUrl = '';
      if (art.url) {
        try {
          const parsedUrl = new URL(art.url);
          if (parsedUrl.protocol === 'https:' || parsedUrl.protocol === 'http:') {
            safeUrl = parsedUrl.href;
          }
        } catch (err) {}
      }
      if (safeUrl) {
        const a = document.createElement('a');
        a.href = safeUrl;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = art.title || '(无标题)';
        li.appendChild(a);
      } else {
        const strong = document.createElement('strong');
        strong.textContent = art.title || '(无标题)';
        li.appendChild(strong);
      }
      if (art.snippet) {
        const div = document.createElement('div');
        div.className = 'hint-inline';
        div.textContent = art.snippet;
        li.appendChild(div);
      }
      list.appendChild(li);
    });
  }

  document.querySelectorAll('.news-search-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      if (btn.dataset.disabledReason) {
        showToast(btn.dataset.disabledReason, 'error');
        return;
      }
      const emailId = btn.dataset.emailId;
      const card = btn.closest('[data-disclosure-card]');
      const form = btn.closest('.disclosure-form');
      const csrfEl = form ? form.querySelector('input[name="csrf_token"]') : null;
      if (!emailId) return;
      const fd = new FormData();
      fd.append('csrf_token', csrfEl ? csrfEl.value : '');
      fd.append('q', btn.dataset.query || '');
      fd.append('days', '90');
      const oldText = btn.textContent;
      btn.disabled = true;
      btn.textContent = '检索新闻库中…';
      try {
        const res = await fetch('/emails/' + encodeURIComponent(emailId) + '/disclosure/news-search', {
          method: 'POST',
          body: fd,
        });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '检索新闻库失败', 'error');
          return;
        }
        renderNewsHits(card, data);
        showToast('新闻库命中 ' + (data.total_hits || 0) + ' 篇相关报道', 'ok');
      } catch (err) {
        showToast('网络异常，检索新闻库失败', 'error');
      } finally {
        btn.disabled = false;
        btn.textContent = oldText;
      }
    });
  });

  const syncHotspotsBtn = document.getElementById('exposure-sync-hotspots-btn');
  if (syncHotspotsBtn) {
    syncHotspotsBtn.addEventListener('click', async function () {
      if (syncHotspotsBtn.dataset.disabledReason) {
        showToast(syncHotspotsBtn.dataset.disabledReason, 'error');
        return;
      }
      const fd = new FormData();
      fd.append('csrf_token', syncHotspotsBtn.dataset.csrfToken || exposureCsrf);
      fd.append('hours', '72');
      const oldText = syncHotspotsBtn.textContent;
      syncHotspotsBtn.disabled = true;
      syncHotspotsBtn.textContent = '同步热点中…';
      try {
        const res = await fetch('/exposure/sync-hotspots', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '同步热点失败', 'error');
          return;
        }
        if (hotspotInput && data.summary_text) {
          hotspotInput.value = data.summary_text;
        }
        showToast('已同步近 ' + (data.hours || 72) + ' 小时 ' + (data.article_count || 0) + ' 篇新闻热点', 'ok');
      } catch (err) {
        showToast('网络异常，同步热点失败', 'error');
      } finally {
        syncHotspotsBtn.disabled = false;
        syncHotspotsBtn.textContent = oldText;
      }
    });
  }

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

  // ---------- Sensitive Reader: Attachment image lightbox ----------
  const lightbox = document.getElementById('att-lightbox');
  const lightboxImg = document.getElementById('att-lightbox-img');
  const lightboxTitle = document.getElementById('att-lightbox-title');
  const lightboxOpen = document.getElementById('att-lightbox-open');
  const lightboxClose = document.getElementById('att-lightbox-close');
  if (lightbox && lightboxImg) {
    function closeLightbox() {
      lightbox.hidden = true;
      lightboxImg.src = '';
    }
    document.querySelectorAll('.att-lightbox-trigger').forEach(function (link) {
      link.addEventListener('click', function (e) {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        const href = link.getAttribute('href') || '';
        if (!href) return;
        lightboxImg.src = href;
        lightboxImg.alt = link.dataset.title || '';
        if (lightboxTitle) lightboxTitle.textContent = link.dataset.title || '附件原图';
        if (lightboxOpen) lightboxOpen.href = href;
        lightbox.hidden = false;
      });
    });
    if (lightboxClose) lightboxClose.addEventListener('click', closeLightbox);
    lightbox.addEventListener('click', function (e) {
      if (e.target === lightbox) closeLightbox();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !lightbox.hidden) closeLightbox();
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

  // ---------- V6.0: LLM API one-click connection test ----------
  const llmTestBtn = document.getElementById('llm-test-btn');
  if (llmTestBtn) {
    llmTestBtn.addEventListener('click', async function () {
      const form = document.getElementById('custom-llm-form');
      const msgEl = document.getElementById('llm-test-msg');
      const csrfEl = form ? form.querySelector('input[name="csrf_token"]') : null;
      const fd = new FormData();
      fd.append('csrf_token', csrfEl ? csrfEl.value : '');
      const oldText = llmTestBtn.textContent;
      llmTestBtn.disabled = true;
      llmTestBtn.textContent = '连接测试中…';
      try {
        const res = await fetch('/settings/llm/test', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          const errText = data.detail || ('HTTP ' + res.status);
          if (msgEl) msgEl.textContent = '测试失败：' + errText;
          showToast('LLM 连接失败：' + errText, 'error');
          return;
        }
        const okText = '连接成功：模型 ' + (data.model || '') + ' · 延迟 ' + (data.latency_ms || 0) + ' ms';
        if (msgEl) msgEl.textContent = okText;
        showToast(okText, 'ok');
      } catch (err) {
        if (msgEl) msgEl.textContent = '网络异常，无法测试 LLM 接口';
        showToast('网络异常，LLM 连接测试失败', 'error');
      } finally {
        llmTestBtn.disabled = false;
        llmTestBtn.textContent = oldText;
      }
    });
  }

  // ---------- V6.0 Layer 2: Event cases manual rebuild ----------
  const casesRebuildBtn = document.getElementById('cases-rebuild-btn');
  if (casesRebuildBtn) {
    casesRebuildBtn.addEventListener('click', async function () {
      const fd = new FormData();
      fd.append('csrf_token', casesRebuildBtn.dataset.csrfToken || '');
      const oldText = casesRebuildBtn.textContent;
      casesRebuildBtn.disabled = true;
      casesRebuildBtn.textContent = '正在重新聚类…';
      try {
        const res = await fetch('/cases/rebuild', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '重新聚类失败', 'error');
          return;
        }
        showToast(
          '聚类完成：共 ' + (data.total_cases || 0) + ' 个事件，升格 ' + (data.escalated_cases || 0) + ' 个，折叠近重复 ' + (data.near_duplicates || 0) + ' 封',
          'ok'
        );
        setTimeout(function () { window.location.reload(); }, 500);
      } catch (err) {
        showToast('网络异常，重新聚类失败', 'error');
      } finally {
        casesRebuildBtn.disabled = false;
        casesRebuildBtn.textContent = oldText;
      }
    });
  }

  // ---------- V6.0 Layer 4: Feedback backtest sandbox ----------
  const backtestBtn = document.getElementById('feedback-backtest-btn');
  if (backtestBtn) {
    backtestBtn.addEventListener('click', async function () {
      const box = document.getElementById('backtest-result-box');
      const meta = document.getElementById('backtest-summary-meta');
      const tbody = document.getElementById('backtest-result-tbody');
      const fd = new FormData();
      fd.append('csrf_token', backtestBtn.dataset.csrfToken || '');
      const oldText = backtestBtn.textContent;
      backtestBtn.disabled = true;
      backtestBtn.textContent = '回测计算中…';
      try {
        const res = await fetch('/feedback/backtest', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '规则回测失败', 'error');
          return;
        }
        if (box) box.hidden = false;
        if (meta) {
          meta.textContent = '共回测 ' + (data.total || 0) + ' 条样本 · 误报拦截率 '
            + (data.fp_fixed || 0) + '/' + (data.fp_total || 0) + ' (' + (data.fp_fix_rate || 0) + '%)'
            + ' · 漏报捞回率 ' + (data.fn_recovered || 0) + '/' + (data.fn_total || 0) + ' (' + (data.fn_recovery_rate || 0) + '%)';
        }
        if (tbody) {
          tbody.replaceChildren();
          const rows = Array.isArray(data.items) ? data.items : [];
          if (!rows.length) {
            const tr = document.createElement('tr');
            const td = document.createElement('td');
            td.colSpan = 6;
            td.textContent = '当前没有可回测的历史误判样本。';
            tr.appendChild(td);
            tbody.appendChild(tr);
          } else {
            rows.forEach(function (it) {
              const tr = document.createElement('tr');
              if (it.improved) tr.className = 'is-done';
              const cells = [
                it.feedback_type === 'FALSE_POSITIVE' ? '误报 FP' : (it.feedback_type === 'FALSE_NEGATIVE' ? '漏报 FN' : it.feedback_type),
                it.subject || '(无标题)',
                (it.old_priority || '') + ' (' + it.old_score + ')',
                (it.new_priority || '') + ' (' + it.new_score + ')',
                (Number(it.delta || 0) >= 0 ? '+' : '') + it.delta,
                it.improved ? '已改善' : '待调优',
              ];
              cells.forEach(function (val) {
                const td = document.createElement('td');
                td.textContent = String(val);
                tr.appendChild(td);
              });
              tbody.appendChild(tr);
            });
          }
        }
        showToast('离线回测完成', 'ok');
      } catch (err) {
        showToast('网络异常，回测失败', 'error');
      } finally {
        backtestBtn.disabled = false;
        backtestBtn.textContent = oldText;
      }
    });
  }

  // ---------- V6.0 Layer 4: Editor identity & collaborative claim locks ----------
  const editorBtn = document.getElementById('editor-identity-btn');
  const editorNameEl = document.getElementById('editor-identity-name');
  function currentEditorName() {
    return (editorBtn && editorBtn.dataset.editor) ? editorBtn.dataset.editor : '本机编辑';
  }
  if (editorBtn) {
    editorBtn.addEventListener('click', async function () {
      const current = currentEditorName();
      const input = window.prompt('请输入当前审稿编辑署名（用于认领锁与操作审计日志，最多 32 字）：', current);
      if (input === null) return;
      const clean = input.trim();
      if (!clean) return;
      const fd = new FormData();
      fd.append('csrf_token', editorBtn.dataset.csrfToken || '');
      fd.append('editor_name', clean);
      try {
        const res = await fetch('/collab/editor', { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '更新编辑署名失败', 'error');
          return;
        }
        const savedName = data.editor_name || clean;
        editorBtn.dataset.editor = savedName;
        if (editorNameEl) editorNameEl.textContent = savedName;
        showToast('当前编辑已切换为：' + savedName, 'ok');
        setTimeout(function () { window.location.reload(); }, 350);
      } catch (err) {
        showToast('网络异常，更新编辑署名失败', 'error');
      }
    });
  }

  document.querySelectorAll('.claim-btn').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      const emailId = btn.dataset.emailId;
      if (!emailId) return;
      const me = currentEditorName();
      const currentOwner = (btn.dataset.claimedBy || '').trim();
      const isRelease = currentOwner && currentOwner === me;
      const isTakeover = currentOwner && currentOwner !== me;
      if (isTakeover) {
        const ok = window.confirm('该线索当前由「' + currentOwner + '」认领审阅中，确定要接管吗？');
        if (!ok) return;
      }
      const fd = new FormData();
      fd.append('csrf_token', btn.dataset.csrfToken || (editorBtn ? editorBtn.dataset.csrfToken : '') || '');
      fd.append('editor_name', me);
      if (isTakeover) fd.append('force', '1');
      const endpoint = isRelease
        ? ('/emails/' + encodeURIComponent(emailId) + '/claim/release')
        : ('/emails/' + encodeURIComponent(emailId) + '/claim');
      btn.disabled = true;
      try {
        const res = await fetch(endpoint, { method: 'POST', body: fd });
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok) {
          showToast(data.detail || '认领操作失败', 'error');
          return;
        }
        const owner = (data.claimed_by || '').trim();
        btn.dataset.claimedBy = owner;
        const card = btn.closest('[data-email-card]');
        const badge = card ? card.querySelector('[data-claim-badge]') : null;
        const emptyHint = card ? card.querySelector('[data-claim-empty]') : null;
        if (owner) {
          if (badge) {
            badge.textContent = '🔒 ' + owner + ' 审阅中';
            badge.hidden = false;
          }
          if (emptyHint) emptyHint.hidden = true;
          btn.textContent = (owner === me) ? '释放认领' : '接管审阅';
          showToast(data.conflict ? ('已由 ' + owner + ' 认领') : ('已认领审阅（' + owner + '）'), data.conflict ? 'error' : 'ok');
        } else {
          if (badge) {
            badge.textContent = '';
            badge.hidden = true;
          }
          if (emptyHint) emptyHint.hidden = false;
          btn.textContent = '认领审阅';
          showToast('已释放认领锁', 'ok');
        }
      } catch (err) {
        showToast('网络异常，认领操作失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });
  });
})();
