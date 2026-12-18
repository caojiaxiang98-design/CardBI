(() => {
  'use strict';
  const endpoint = '/api/v1/local-validation/dashboard/observed-reports';
  function init() {
    const button = document.getElementById('observed-reports-load');
    const status = document.getElementById('observed-reports-status');
    const list = document.getElementById('observed-reports-list');
    if (!button || !status || !list) return;
    let busy = false;
    button.addEventListener('click', async () => {
      if (busy) return;
      busy = true; button.disabled = true;
      status.textContent = '正在读取已导出报告列表；不会发起采集。';
      try {
        const response = await fetch(endpoint, {method: 'GET', credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: 'no-store', headers: {'Accept': 'application/json'}});
        if (!response.ok) {
          status.textContent = response.status === 401 ? '请先登录本机会话，再手动查看报告。' : '报告列表暂不可用，请稍后手动重试。';
          list.replaceChildren(); return;
        }
        const body = await response.json();
        if (!body || !Array.isArray(body.reports) || body.reports.length > 1000 || typeof body.correlation_id !== 'string') throw new Error('INVALID_LIST');
        const items = body.reports.map(report => {
          if (!report || typeof report.report_id !== 'string' || !/^[0-9a-f]{64}$/.test(report.report_id) || report.coverage !== 'unverified' ||
              typeof report.business_date !== 'string' || !/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(report.business_date) ||
              typeof report.institution_id !== 'string' || report.institution_id.length > 256 || typeof report.title !== 'string' || report.title.length > 1024) throw new Error('INVALID_REPORT');
          const item = document.createElement('li');
          const link = document.createElement('a');
          link.href = endpoint + '/' + report.report_id + '/html';
          link.target = '_blank'; link.rel = 'noopener noreferrer';
          link.textContent = report.business_date + ' · ' + report.institution_id + ' · ' + report.title + ' · 非正式 / 全天完整性未核实';
          item.append(link); return item;
        });
        list.replaceChildren(...items);
        status.textContent = items.length ? '已列出保留文件生成的非正式报告；不代表完整输入或正式发布。可再次点击手动刷新。' : '暂无可查看的已导出报告；不会自动采集。';
      } catch (_) {
        list.replaceChildren();
        status.textContent = '报告列表暂不可用，请稍后手动重试。';
      } finally {
        busy = false; button.disabled = false;
      }
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, {once: true});
  else init();
})();
