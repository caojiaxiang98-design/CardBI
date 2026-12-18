export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

const errors: Record<number, string> = {
  401: '接口请求被拒绝，请检查本机服务配置。',
  403: '接口请求被拒绝，请检查本机服务配置。',
  404: '未找到请求的任务或报告。',
  409: '任务状态已变化或重试条件未满足，请刷新进度后重试。',
  422: '请求参数未通过校验，请检查日期范围和筛选条件。',
};

export async function api<T>(path: string, options: {
  body?: object;
  signal?: AbortSignal;
} = {}): Promise<T> {
  const response = await fetch(`/api/${path}`, {
    method: options.body ? 'POST' : 'GET',
    headers: {
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: options.body ? JSON.stringify(options.body) : undefined,
    signal: options.signal,
    cache: 'no-store',
    redirect: 'error',
  });
  if (!response.ok) {
    throw new ApiError(response.status, errors[response.status] ?? `接口请求失败（HTTP ${response.status}）。`);
  }
  return response.json();
}

export function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : '无法读取接口响应，请检查服务连接后重试。';
}
