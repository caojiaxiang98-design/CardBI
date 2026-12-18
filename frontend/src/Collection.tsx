import { useEffect, useState } from 'react';
import { api, ApiError, errorMessage } from './api';
import {
  canRetry, collectionDates, dayCounts, profileNames, retryRequest, stateNames,
} from './collection-data';
import type { DayResult, Job, JobSummary, Source, Unit } from './collection-data';

type Catalog = { sources: Source[]; default_end_date: string };
const jobsPath = 'collection/jobs';
const jobPath = (id: string) => `${jobsPath}/${encodeURIComponent(id)}`;

const progressLabels = {
  total: '全部', queued: '排队', running: '执行中', completed: '完成',
  no_records: '无记录', failed: '失败', needs_review: '待核验',
};

const scopeLabels: Record<string, string> = {
  institution_id: '机构', payment_channel_id: '通道', merchant_id: '商户', mcc_id: 'MCC',
};

const errors: Record<string, string> = {
  backend_interrupted: '后端执行中断',
  collector_interrupted: '采集进程中断',
  collector_timeout: '采集超时',
  upstream_state_unknown: '无法确认上游请求状态',
  configuration_changed: '采集配置已变更',
  source_content_changed: '源端内容与已验收批次不同',
  row_count_mismatch: '源端与文件行数不一致',
  duplicate_source_rows: '源端包含重复记录',
  row_limit: '超过导出行数上限',
  validation_failed: '入库校验失败',
  source_failed: '源端请求失败',
  source_view_busy: 'BI 视图被占用；确认原查询结束、视图空闲后再重试',
  source_response_timeout: 'CLI 等待 BI 响应超时；原查询状态待确认，未继续导出或入库',
  source_result_invalid: 'CLI 未确认查询成功，请查看本次响应记录',
  source_count_missing: 'CLI 未提供源端总行数，已停止导出和入库',
  source_count_invalid: 'CLI 返回的总行数类型或范围无效',
  source_count_conflict: 'CLI 返回的计数互相矛盾，已停止入库',
};

function scopeName(source: Source) {
  return Object.entries(source.scope)
    .map(([key, value]) => `${scopeLabels[key] ?? key} ${value}`).join(' · ') || '全部配置范围';
}

function unitDays(unit: Unit) {
  const { start_date, end_date } = unit.parameters;
  const results = unit.result?.days ?? [];
  const daily = new Map(results.filter(row => row.day).map(row => [row.day, row]));
  const rows: { label: string; result?: DayResult; status: string }[] = results
    .filter(row => !row.day)
    .map(row => ({ label: dateRange(row.start_date ?? start_date, row.end_date ?? end_date),
      result: row, status: '源端无记录' }));
  // A zero-count window is one observation across the full range.
  if (rows.length && !daily.size) return rows;
  for (let time = Date.parse(start_date); time <= Date.parse(end_date); time += 86_400_000) {
    const day = new Date(time).toISOString().slice(0, 10);
    const result = daily.get(day);
    rows.push({ label: day, result, status: result
      ? result.status === 'committed' ? '已入库' : '范围内无记录'
      : unit.status === 'completed' || unit.status === 'no_records' ? '日结果未返回' : stateNames[unit.status] });
  }
  return rows;
}

function dateRange(start: string, end: string) {
  return start === end ? start : `${start} 至 ${end}`;
}

function UnitCard({ unit, pending, onRetry }: {
  unit: Unit; pending: boolean; onRetry: (unit: Unit, confirmed: boolean) => void;
}) {
  const [confirmed, setConfirmed] = useState(false);
  const { parameters, status, result } = unit;
  return <details className="unit">
    <summary>
      <strong>{profileNames[parameters.profile] ?? parameters.profile}</strong>
      <span>{scopeName(parameters)}</span>
      <span>{dateRange(parameters.start_date, parameters.end_date)}</span>
      <span className={`badge ${status}`}>{stateNames[status]}</span>
    </summary>
    <div className="unit-body">
      <div className="table-scroll" tabIndex={0} role="region" aria-label="每日采集结果">
        <table>
          <thead><tr>{['日期', '日结果', '源端行数', 'CSV 行数', '范围内行数', '新增入库', '已存在', '重复']
            .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
          <tbody>{unitDays(unit).map(({ label, result, status }) => <tr key={label}>
            <td>{label}</td><td>{status}</td>
            {dayCounts(result).map((count, index) => <td key={index}>{count ?? '—'}</td>)}
          </tr>)}</tbody>
        </table>
      </div>
      {result?.error && <p className="unit-error">{errors[result.error] ?? '采集未完成'}</p>}
      {unit.resolved_at && <p className="muted">已安排重试</p>}
      {canRetry(unit) && <div className="retry">
        {status === 'needs_review' && <label className="checkbox">
          <input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
          我已确认此单元的上游请求已空闲
        </label>}
        <button type="button" className="secondary" disabled={pending || (status === 'needs_review' && !confirmed)}
          onClick={() => {
            onRetry(unit, confirmed);
            setConfirmed(false);
          }}>重试此单元</button>
      </div>}
    </div>
  </details>;
}

export function Collection({ active }: { active: boolean }) {
  const [catalog, setCatalog] = useState<Catalog>();
  const [recent, setRecent] = useState<JobSummary[]>([]);
  const [selected, setSelected] = useState('');
  const [job, setJob] = useState<Job>();
  const [refresh, setRefresh] = useState(0);
  const [catalogError, setCatalogError] = useState('');
  const [recentError, setRecentError] = useState('');
  const [pollError, setPollError] = useState('');
  const [actionError, setActionError] = useState('');
  const [action, setAction] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    api<Catalog>('collection/sources', options).then(data => {
      setCatalog(data);
      setCatalogError('');
    }).catch(error => {
      if (!controller.signal.aborted) setCatalogError(errorMessage(error));
    });
    api<JobSummary[]>(jobsPath, options).then(data => {
      setRecent(data);
      setRecentError('');
      setSelected(current => current || data[0]?.id || '');
    }).catch(error => {
      if (!controller.signal.aborted) setRecentError(errorMessage(error));
    });
    return () => controller.abort();
  }, [active, refresh]);

  useEffect(() => {
    if (!active || !selected) return;
    const controller = new AbortController();
    let timer: number | undefined;
    async function poll() {
      try {
        const data = await api<Job>(jobPath(selected), { signal: controller.signal });
        if (controller.signal.aborted) return;
        setJob(data);
        setPollError('');
        if (data.progress.queued + data.progress.running > 0) timer = window.setTimeout(poll, 2000);
      } catch (error) {
        if (controller.signal.aborted) return;
        setPollError(errorMessage(error));
        if (!(error instanceof ApiError && [401, 403, 404].includes(error.status))) {
          timer = window.setTimeout(poll, 5000);
        }
      }
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [selected, active, refresh]);

  async function mutate(path: string, buildBody: () => object) {
    setBusy(true);
    setActionError('');
    setAction('');
    try {
      const response = await api<{ job_id: string; planned_units?: number }>(path, { body: buildBody() });
      setPollError('');
      setSelected(response.job_id);
      setRefresh(current => current + 1);
      setAction(response.planned_units == null ? '已提交重试任务。' : `已提交任务，共 ${response.planned_units} 个计划单元。`);
    } catch (error) {
      setActionError(errorMessage(error));
      if (error instanceof ApiError && error.status === 409) setRefresh(current => current + 1);
    } finally {
      setBusy(false);
    }
  }

  const currentJob = job?.id === selected ? job : undefined;
  const sources = catalog?.sources ?? [];
  const profiles = [...new Set(sources.map(source => source.profile))];

  return <>
    <section className="panel">
      <h2>创建采集任务</h2>
      <p className="muted">默认覆盖全部已启用范围 · 结束日期默认北京时间昨天{catalog ? `（${catalog.default_end_date}）` : ''}</p>
      <form onSubmit={event => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        void mutate(jobsPath, () => {
          const institution = String(form.get('institution') ?? '');
          const channel = String(form.get('channel') ?? '');
          const chosenProfiles = form.getAll('profiles');
          return {
            ...collectionDates(String(form.get('start')), String(form.get('end')), catalog?.default_end_date ?? ''),
            ...(chosenProfiles.length ? { profiles: chosenProfiles } : {}),
            ...(institution ? { institution_id: institution } : {}),
            ...(channel ? { payment_channel_id: channel } : {}),
          };
        });
      }}>
        <fieldset disabled={busy}>
          <div className="fields">
            <label>开始日期<input type="date" name="start" /></label>
            <label>结束日期<input type="date" name="end" /></label>
            <button>开始采集</button>
          </div>
          <p className="muted">开始日期留空时，仅采集结束日。</p>
          <details className="advanced">
            <summary>高级筛选</summary>
            <div className="fields">
              <label>机构<ScopeSelect sources={sources} name="institution" scopeKey="institution_id" /></label>
              <label>支付通道<ScopeSelect sources={sources} name="channel" scopeKey="payment_channel_id" /></label>
            </div>
            {profiles.length > 0 && <fieldset className="profile-options">
              <legend>数据来源（留空为全部）</legend>
              {profiles.map(profile => <label className="checkbox" key={profile}>
                <input type="checkbox" name="profiles" value={profile} />{profileNames[profile] ?? profile}
              </label>)}
            </fieldset>}
          </details>
        </fieldset>
      </form>
      {catalogError && <p role="alert" className="notice error">{catalogError}</p>}
      {actionError && <p role="alert" className="notice error">{actionError}</p>}
      {action && <p role="status" className="notice">{action}</p>}
    </section>
    <section className="panel">
      <h2>采集进度</h2>
      <div className="fields">
        <label>最近任务<select value={selected} disabled={busy} onChange={event => {
          setSelected(event.target.value);
          setPollError('');
        }}>
          <option value="">选择任务</option>
          {selected && !recent.some(item => item.id === selected) && <option value={selected}>{selected}</option>}
          {recent.map(item => <option key={item.id} value={item.id}>
            {dateRange(item.start_date, item.end_date)} · {item.id.slice(0, 8)}{item.retry_of ? '（重试）' : ''}
          </option>)}
        </select></label>
        <button type="button" className="secondary" onClick={() => setRefresh(current => current + 1)}>刷新进度</button>
      </div>
      {recentError && <p role="alert" className="notice error">{recentError}</p>}
      {pollError && <p role="alert" className="notice error">{pollError}</p>}
      {selected && !currentJob && !pollError && <p role="status">正在读取进度…</p>}
      {currentJob && <>
        <dl className="progress" aria-live="polite">
          {Object.entries(progressLabels).map(([key, label]) => <div key={key}>
            <dt>{label}</dt><dd>{currentJob.progress[key as keyof Job['progress']]}</dd>
          </div>)}
        </dl>
        <p className="muted">展开任务单元查看日期与计数。— 表示接口未提供计数；多日窗口的源端与 CSV 总行数可能重复显示。</p>
        {currentJob.units.map(unit => <UnitCard key={unit.id} unit={unit} pending={busy}
          onRetry={(item, confirmed) => void mutate(`${jobPath(currentJob.id)}/retry`, () => retryRequest(item, confirmed))} />)}
      </>}
    </section>
  </>;
}

function ScopeSelect({ sources, name, scopeKey }: { sources: Source[]; name: string; scopeKey: string }) {
  const values = [...new Set(sources.map(source => source.scope[scopeKey]).filter(Boolean))].sort();
  return <select name={name}>
    <option value="">全部</option>
    {values.map(value => <option key={value}>{value}</option>)}
  </select>;
}
