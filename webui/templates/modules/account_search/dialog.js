function bindEmailSearchDialog(open, getActive, setRange) {
  const dialog = document.getElementById('emailSearchDialog');
  const input = dialog.querySelector('textarea');
  const counts = dialog.querySelector('[role="status"]');
  const apply = document.getElementById('emailSearchApply');
  let draft = [];

  function firstColumns(text) {
    return text.split(/\r\n?|\n/).map(line => {
      const separator = line.indexOf('----');
      if (separator < 0) return line;
      return line.slice(0, separator).trim() || '（缺少邮箱）';
    }).join('\n');
  }

  function updateDraft() {
    if (input.value.includes('----')) input.value = firstColumns(input.value);
    const unique = new Set();
    const invalid = [];
    let total = 0;
    for (const [index, line] of input.value.split('\n').entries()) {
      const email = line.trim().toLowerCase();
      if (!email) continue;
      total++;
      if (email.length > 254 || !/^[a-z0-9_%+-]+(?:\.[a-z0-9_%+-]+)*@[a-z0-9-]+(?:\.[a-z0-9-]+)+$/.test(email)
          || email.split('@')[1].split('.').some(label => label.startsWith('-') || label.endsWith('-') || label.length > 63)) {
        invalid.push(index + 1);
      } else {
        unique.add(email);
      }
    }
    draft = [...unique];
    const duplicates = total - draft.length - invalid.length;
    counts.querySelector('span').textContent = `已输入 ${total} 条 · 有效 ${draft.length} · 重复 ${duplicates} · 格式错误 ${invalid.length}`;
    counts.querySelector('small').textContent = invalid.length
      ? `将跳过第 ${invalid.slice(0, 10).join('、')}${invalid.length > 10 ? '…' : ''} 行` : '';
    apply.disabled = !draft.length;
  }

  open.addEventListener('click', () => {
    input.value = getActive().join('\n');
    updateDraft();
    dialog.showModal();
  });
  // 粘贴时截掉附加列，原文不进入文本框、浏览器存储或查询请求。
  input.addEventListener('paste', event => {
    event.preventDefault();
    input.setRangeText(firstColumns(event.clipboardData.getData('text/plain')), input.selectionStart, input.selectionEnd, 'end');
    updateDraft();
  });
  input.addEventListener('input', updateDraft);
  dialog.querySelector('.es-close').addEventListener('click', () => dialog.close());
  document.getElementById('emailSearchCancel').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    input.value = '';
    draft = [];
  });
  apply.addEventListener('click', () => {
    if (!draft.length) return;
    setRange(draft);
    dialog.close();
  });
}
