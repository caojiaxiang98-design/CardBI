import { ApiError } from './api.ts';

export type Source = {
  profile: string;
  scope: Record<string, string>;
};

export type UnitState = 'queued' | 'count' | 'export' | 'validate' | 'persist' |
  'completed' | 'no_records' | 'failed' | 'needs_review';

export type DayResult = {
  day?: string;
  start_date?: string;
  end_date?: string;
  status: 'committed' | 'no_records';
  source_rows?: number | null;
  csv_rows?: number | null;
  scoped_rows?: number | null;
  inserted_rows?: number | null;
  existing_rows?: number | null;
  duplicates?: number | null;
};

export type Unit = {
  id: string;
  parameters: Source & { start_date: string; end_date: string };
  status: UnitState;
  resolved_at: string | null;
  result: { days?: DayResult[]; error?: string } | null;
};

export type JobSummary = {
  id: string;
  start_date: string;
  end_date: string;
  created_at: string;
  retry_of: string | null;
};

export type Job = JobSummary & {
  progress: Record<'total' | 'queued' | 'running' | 'completed' | 'no_records' | 'failed' | 'needs_review', number>;
  units: Unit[];
};

export const profileNames: Record<string, string> = {
  overseas_card_transactions: '海外卡交易流水',
  card_orders: '订单2',
  merchant_summary: '商户汇总',
  chargeback_events: '拒付',
  fraud_events: '欺诈',
  wallet_daily: '钱包日结',
  merchant: '商户资料',
  mcc: 'MCC 资料',
};

export const stateNames: Record<UnitState, string> = {
  queued: '排队', count: '源端计数', export: '导出', validate: '校验', persist: '入库',
  completed: '完成', no_records: '无记录', failed: '失败', needs_review: '待核验',
};

export function collectionDates(start: string, end: string, serverDefault: string) {
  const first = start || end || serverDefault;
  const last = end || serverDefault;
  if (!first || !last) throw new ApiError(422, '默认结束日期尚未加载，请填写结束日期或重新读取采集范围。');
  const days = (Date.parse(last) - Date.parse(first)) / 86_400_000;
  if (days < 0 || days >= 366) throw new ApiError(422, '采集日期范围须为 1 至 366 天（含首尾）。');
  return { start_date: first, ...(end ? { end_date: end } : {}) };
}

export function dayCounts(result?: DayResult) {
  // The current queue uses source_rows for the parsed CSV total on imported day
  // results. The importer verifies equality with the upstream count first.
  return [
    result?.source_rows, result?.csv_rows === undefined && result?.day ? result.source_rows : result?.csv_rows,
    result?.scoped_rows, result?.inserted_rows, result?.existing_rows, result?.duplicates,
  ];
}

export function canRetry(unit: Pick<Unit, 'status' | 'resolved_at'>) {
  return !unit.resolved_at && (unit.status === 'failed' || unit.status === 'needs_review');
}

export function retryRequest(unit: Pick<Unit, 'id' | 'status' | 'resolved_at'>, confirmed: boolean) {
  if (!canRetry(unit)) throw new ApiError(409, '仅可重试尚未处理的失败或待核验单元。');
  if (unit.status === 'needs_review' && !confirmed) {
    throw new ApiError(409, '请先确认该单元的上游请求已空闲。');
  }
  return { unit_ids: [unit.id], confirmed_source_idle: unit.status === 'needs_review' && confirmed };
}
