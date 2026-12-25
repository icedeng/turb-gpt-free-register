(() => {
  const $ = (s) => document.querySelector(s)
  const $$ = (s) => Array.from(document.querySelectorAll(s))

  const input = $('#account-import-lines')
  const result = $('#account-import-example')
  const submit = $('#submit-local-accounts')

  function parseLocalRecords (text) {
    const rows = []
    const seen = new Set()
    for (const [index, raw] of text.split(/\r\n?|\n/).entries()) {
      const line = raw.trim()
      if (!line) continue
      const fail = message => { throw new Error(`第 ${index + 1} 行${message}`) }
      const match = line.match(/^([a-zA-Z0-9_.%+-]+@[a-zA-Z0-9-]+?(?:\.[a-zA-Z0-9-]+?)+?)(?: *(----|---|====|\t|\+|,) *| +)(.*)$/)
      if (!match || match[1].length > 254 || match[1].includes('..')) {
        fail('请按「邮箱、ChatGPT 密码、2FA、可选取码接口」的顺序填写')
      }
      const [, email, separator, rest] = match
      const parts = rest.split(separator || / +/)
      // 第四列 URL 查询参数中也可能出现分隔符。
      if (parts.length > 3 && /^https?:\/\//i.test(parts[2].trim())) {
        parts.splice(2, parts.length - 2, parts.slice(2).join(separator || ' '))
      }
      if (parts.length !== 2 && parts.length !== 3) fail('列数有误，建议改用制表符分隔')
      const [registration_password, totp_secret, code_url = ''] = parts.map(value => value.trim())
      if (!registration_password || !totp_secret) fail('缺少 ChatGPT 密码或 2FA')
      if (parts.length === 3) {
        let url
        try { url = new URL(code_url) } catch { fail('邮箱取码接口地址无效') }
        if (!['http:', 'https:'].includes(url.protocol) || /\s/.test(code_url)) fail('取码接口需为 HTTP 或 HTTPS 地址')
      }
      if (seen.has(email.toLowerCase())) fail('邮箱在本批次重复，请保留一条完整记录')
      seen.add(email.toLowerCase())
      rows.push({ email, registration_password, totp_secret, code_url })
    }
    if (!rows.length) throw new Error('请先粘贴完整账号记录')
    return rows
  }

  result.addEventListener('click', () => {
    input.value = input.value ? '' : input.defaultValue
    result.textContent = input.value ? '清空示例' : '填入示例'
  })

  submit.addEventListener('click', async () => {
    submit.disabled = input.disabled = true
    result.textContent = '正在导入…'
    try {
      const records = parseLocalRecords(input.value)
      console.log('导入数据：', records)
      const data = await api('/api/accounts/import-local', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ records })
      })
      console.log('返回结果：', data)
      if (!data.ok) throw new Error(data.error || '未收到导入结果')
      input.value = ''
      result.textContent = `导入完成，新增 ${data.inserted} 个，补齐 ${data.updated} 个，跳过 ${data.skipped} 个重复邮箱。`
      loadSummary()
    } catch (e) {
      result.textContent = `导入失败，${e.message}`
    } finally {
      submit.disabled = input.disabled = false
    }
  })

})()
