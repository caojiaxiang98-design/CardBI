export type NewReport = {
  start_date: string;
  end_date: string;
  currency?: string;
  payment_channel_id?: string;
  comparison_start_date?: string;
  comparison_end_date?: string;
  narrative_overrides: Record<string, string>;
  narrative_variables: Record<string, string>;
};

export function reportRequest(data: FormData): NewReport {
  const value = (name: string) => String(data.get(name) || '').trim();
  const start_date = value('start');
  const end_date = value('end');
  if (!start_date || !end_date || start_date > end_date) {
    throw new Error('报告开始日期须早于或等于结束日期。');
  }
  const comparison_start_date = value('comparison_start');
  const comparison_end_date = value('comparison_end');
  if (Boolean(comparison_start_date) !== Boolean(comparison_end_date)
    || comparison_start_date > comparison_end_date) {
    throw new Error('请完整填写比较期起止日期，开始日期须早于或等于结束日期。');
  }
  const count = value('chargeback_count');
  const success = value('chargeback_success_count');
  if (Boolean(count) !== Boolean(success)) throw new Error('请同时填写拒付笔数和成功交易分母，或同时留空。');
  if ((count && !/^\d+$/.test(count)) || (success && !/^[1-9]\d*$/.test(success))) {
    throw new Error('拒付笔数须为非负整数，成功交易分母须为正整数。');
  }
  const narrative_variables: Record<string, string> = {};
  for (const name of ['chargeback_month', 'chargeback_count', 'chargeback_success_count']) {
    if (value(name)) narrative_variables[name] = value(name);
  }
  const currency = value('currency').toUpperCase();
  const channel = value('channel');
  const assessment = value('chargeback_assessment');
  const narrative_overrides: Record<string, string> = assessment ? { chargeback_assessment: assessment } : {};
  const noteIds = data.getAll('narrative_note_id');
  const noteTexts = data.getAll('narrative_note_text');
  for (let index = 0; index < noteIds.length; index++) {
    const id = String(noteIds[index]).trim();
    const text = String(noteTexts[index] || '').trim();
    if (!id && !text) continue;
    if (!/^[a-z][a-z0-9_-]{0,95}$/.test(id) || !text) throw new Error('请为每条固定文案填写模块标识和内容。');
    if (Object.hasOwn(narrative_overrides, id)) throw new Error('固定文案的模块标识不能重复。');
    narrative_overrides[id] = text;
  }
  return {
    start_date, end_date,
    ...(currency ? { currency } : {}),
    ...(channel ? { payment_channel_id: channel } : {}),
    ...(comparison_start_date ? { comparison_start_date, comparison_end_date } : {}),
    narrative_variables,
    narrative_overrides,
  };
}
