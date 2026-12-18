import { useEffect, useRef, useState } from 'react';
import { api, errorMessage } from './api';
import { reportRequest } from './report-request';
import { ReportDocument } from './ReportDocument';
import type { Report } from './ReportDocument';

export function Reports() {
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState('');
  const [exportError, setExportError] = useState('');
  const [noteEditors, setNoteEditors] = useState<number[]>([]);
  const nextNoteId = useRef(0);
  const request = useRef<AbortController>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function load(path: string, body?: object) {
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError('');
    setExportError('');
    try {
      const result = await api<Report>(path, { body, signal: controller.signal });
      if (!controller.signal.aborted) setReport(result);
    } catch (error) {
      if (!controller.signal.aborted) setError(errorMessage(error));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  async function download() {
    if (!report) return;
    setExporting(true);
    setExportError('');
    try {
      const { exportReport } = await import('./export-report');
      await exportReport(report);
    } catch (error) {
      setExportError(error instanceof Error && error.message.startsWith('报告过长')
        ? error.message : 'PNG 生成失败，请重试。');
    } finally {
      setExporting(false);
    }
  }

  return <>
    <section className="panel">
      <h2>交易报告</h2>
      <form onSubmit={event => {
        event.preventDefault();
        const data = new FormData(event.currentTarget);
        try {
          void load('reports', reportRequest(data));
        } catch (error) {
          setError(error instanceof Error ? error.message : '请检查报告条件。');
        }
      }}>
        <fieldset className="fields" disabled={busy || exporting}>
          <label>开始日期<input type="date" name="start" defaultValue="2026-10-22" required /></label>
          <label>结束日期<input type="date" name="end" defaultValue="2026-10-29" required /></label>
          <label>币种<input name="currency" placeholder="全部" maxLength={3} pattern="[A-Za-z]{3}" /></label>
          <label>支付通道<input name="channel" placeholder="全部" maxLength={64} /></label>
        </fieldset>
        <fieldset className="comparison-fields" disabled={busy || exporting}>
          <legend>环比基数 · 日均口径</legend>
          <div className="fields">
            <label>比较期开始日期<input type="date" name="comparison_start" defaultValue="2026-10-16" /></label>
            <label>比较期结束日期<input type="date" name="comparison_end" defaultValue="2026-10-22" /></label>
          </div>
          <p className="muted">可与本期部分重叠。笔数和金额按各期自然日数折算日均，成功率按各期成功笔数与总笔数计算。</p>
        </fieldset>
        <details className="advanced narrative-settings">
          <summary>报告说明与可配置变量</summary>
          <fieldset disabled={busy || exporting}>
            <p className="muted">留空时按数据覆盖显示结果或待补齐；人工填写的变量和说明随报告保存，标注为人工配置。</p>
            <div className="fields">
              <label>拒付统计月份<input name="chargeback_month" defaultValue="10月" maxLength={24} /></label>
              <label>拒付笔数<input name="chargeback_count" inputMode="numeric" pattern="[0-9]+" placeholder="待配置" /></label>
              <label>成功交易分母<input name="chargeback_success_count" inputMode="numeric" pattern="[1-9][0-9]*" placeholder="待配置" /></label>
            </div>
            <label className="narrative-editor">拒付率判定 · 固定说明
              <textarea name="chargeback_assessment" rows={3} maxLength={2000}
                defaultValue="低于行业标准值；拒付均为单卡多笔欺诈形态，未出现批量拒付" />
            </label>
            <p className="muted">月份、笔数和分母可配置，比例统一由后端计算。固定说明属于人工判断，请在生成报告前核对。</p>
            <div className="fixed-notes">
              <h3>其他总结的固定文案</h3>
              <p className="muted">选择已打开报告中的总结模块，或填写其模块标识。模板可引用后端支持的 {'{{变量名}}'}。</p>
              <datalist id="report-note-options">
                {report?.chapters.flatMap(chapter => (chapter.modules || []).filter(module => module.kind === 'note')
                  .map(module => <option key={`${chapter.id}-${module.id}`} value={module.id}>{chapter.title} · {module.title}</option>))}
              </datalist>
              {noteEditors.map(editor => <div className="fixed-note-editor" key={editor}>
                <label>总结模块<input name="narrative_note_id" list="report-note-options" placeholder="选择或填写模块标识" maxLength={96} /></label>
                <label>固定文案或模板<textarea name="narrative_note_text" rows={3} maxLength={2000} /></label>
                <button type="button" className="secondary" onClick={() => setNoteEditors(current => current.filter(id => id !== editor))}>移除此文案</button>
              </div>)}
              <button type="button" className="secondary" onClick={() => {
                const id = nextNoteId.current++;
                setNoteEditors(current => [...current, id]);
              }}>添加固定文案</button>
            </div>
          </fieldset>
        </details>
        <button className="generate-report" disabled={busy || exporting}>生成报告</button>
      </form>
      <div className="report-actions">
        <form className="fields" onSubmit={event => {
          event.preventDefault();
          const id = String(new FormData(event.currentTarget).get('id')).trim();
          if (id) void load(`reports/${encodeURIComponent(id)}`);
        }}>
          <label>报告编号<input name="id" required /></label>
          <button className="secondary" disabled={busy || exporting}>打开报告</button>
        </form>
        {report && <button type="button" className="secondary" onClick={() => void download()} disabled={busy || exporting}>
          {exporting ? '正在生成 PNG…' : '导出 PNG'}
        </button>}
      </div>
      {busy && <p role="status">正在读取报告…</p>}
      {error && <p role="alert" className="notice error">{error}</p>}
      {exportError && <p role="alert" className="notice error">{exportError}</p>}
    </section>
    {report && <ReportDocument report={report} />}
  </>;
}
