// 本地扩展：只管理本次页面的批量邮箱范围，不覆盖上游 api、分页或刷新函数。
(() => {
  const tab = document.getElementById('tab-accounts');
  const search = tab.querySelector('#qAccountsV2, #qAccounts');
  const toolbar = tab.querySelector('#accountsToolbarV2, .accounts-actionbar');
  const body = tab.querySelector('#accountsBodyV2, #accountsBody');
  if (!search || !toolbar || !body) return;

  const open = document.getElementById('emailSearchOpen');
  const results = document.getElementById('emailSearchResults');
  const clear = results.querySelector('.es-clear');
  const summary = results.querySelector('[role="status"]');
  const missing = results.querySelector('details');
  let active = [];

  // 上游合并检查点：按钮紧跟搜索框，筛选提示放在原工具栏之前。
  open.className = search.id === 'qAccountsV2' ? 'jobs-tb-btn' : 'btn';
  search.parentElement.after(open);
  open.hidden = false;
  toolbar.before(results);

  // 工具栏会随勾选重设 disabled。单独使用 inert，清除时保留上游自己的按钮状态。
  function syncToolbar() {
    if (active.length) {
      for (const button of toolbar.querySelectorAll('button:not([inert])')) {
        if (/^btn(?:NoteSelectedAccounts|ArchiveSelectedAccounts|CopySelectedEmails)(?:V2)?$/.test(button.id)) continue;
        button.inert = true;
        button.dataset.emailSearchLocked = '';
      }
    } else {
      for (const button of toolbar.querySelectorAll('[data-email-search-locked]')) {
        button.inert = false;
        delete button.dataset.emailSearchLocked;
      }
    }
  }

  // 原表每次重绘都会生成新按钮，只保留本地管理和套餐详情。
  function limitRowActions() {
    for (const button of body.querySelectorAll('button')) {
      if (!button.matches('[data-account-note], [data-account-archive], [data-acc-more-toggle], [data-promo-details]')) {
        button.disabled = true;
      }
    }
  }

  function totpStatus(row) {
    if (row.totp_enabled) return '已启用';
    if (row.totp_setup_status === 'queued') return '排队中';
    if (row.totp_setup_status === 'running') return '开启中';
    return row.totp_setup_status === 'failed' ? '设置失败' : '未启用';
  }

  function setRange(emails) {
    active = emails;
    ACCOUNT_SELECTED.clear();
    PAGERS.accounts.page = 1;
    planStatusRevision = '';
    ACCOUNTS = [];
    ACCOUNTS_TOTAL = 0;
    syncToolbar();
    renderAccounts();
    results.hidden = !active.length;
    missing.hidden = true;
    missing.open = false;
    missing.querySelector('pre').textContent = '';
    summary.textContent = '正在筛选…';
    clear.textContent = `批量邮箱 ${active.length} 条  ×`;
    return loadAccounts();
  }

  async function load(filters, signal) {
    const emails = active;
    const { page, size } = PAGERS.accounts;
    let data;
    try {
      data = await api('/api/accounts/batch-search', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify({ emails, filters, page, size })
      });
      if (!data.ok || !Array.isArray(data.items) || !Array.isArray(data.missing)) throw new Error('未收到批量搜索结果');
    } catch (error) {
      if (active === emails && !accountsReloadPending) {
        summary.textContent = '筛选更新失败，请点击“刷新账号”重试。';
        missing.hidden = true;
      }
      throw error;
    }
    // 模块只维护筛选提示。丢弃过期响应、页码回退和渲染均由 loadAccounts 处理。
    if (active !== emails || accountsReloadPending) return data;
    summary.textContent = `库内匹配 ${emails.length - data.missing.length} · 未匹配 ${data.missing.length} · 当前筛选 ${data.total} 条`;
    if (!data.total && emails.length > data.missing.length) summary.textContent += '，请检查归档范围和其他筛选条件';
    missing.hidden = !data.missing.length;
    missing.querySelector('pre').textContent = data.missing.join('\n');
    return data;
  }

  bindEmailSearchDialog(open, () => active, setRange);
  clear.addEventListener('click', () => setRange([]));
  window.accountEmailSearch = { get active() { return active.length > 0; }, load, limitRowActions, totpStatus };
})();
