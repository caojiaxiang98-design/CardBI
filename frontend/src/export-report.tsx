import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { toBlob } from 'html-to-image';
import { ReportDocument } from './ReportDocument';
import type { Report } from './ReportDocument';

export async function exportReport(report: Report) {
  const frame = document.createElement('div');
  frame.className = 'export-frame';
  frame.setAttribute('aria-hidden', 'true');
  document.body.append(frame);
  const root = createRoot(frame);
  try {
    flushSync(() => root.render(<ReportDocument report={report} />));
    await document.fonts.ready;
    const documentNode = frame.firstElementChild as HTMLElement;
    const height = documentNode.scrollHeight;
    const width = documentNode.scrollWidth;
    // Stay below Chromium's canvas dimensions and cap peak memory on long tables.
    const pixelRatio = Math.min(2, 16_384 / Math.max(width, height), Math.sqrt(24_000_000 / (width * height)));
    if (pixelRatio < 0.75) throw new Error('报告过长，无法生成清晰的单张 PNG。请缩短报告日期范围。');
    const blob = await toBlob(documentNode, { width, height, pixelRatio, backgroundColor: '#e8edf5' });
    if (!blob || blob.size === 0) throw new Error('PNG 生成失败，请重试。');
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `CardBI-${report.start_date}-${report.end_date}.png`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  } finally {
    root.unmount();
    frame.remove();
  }
}
