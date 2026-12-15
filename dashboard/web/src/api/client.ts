export class AuthError extends Error {
  constructor() {
    super('not logged in')
  }
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message)
  }
}

async function detail(res: Response): Promise<string> {
  try {
    const body = await res.json()
    return typeof body?.detail === 'string' ? body.detail : res.statusText
  } catch {
    return res.statusText || `HTTP ${res.status}`
  }
}

export async function request(path: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(path, { credentials: 'same-origin', ...init })
  if (res.status === 401 && !path.startsWith('/api/login')) throw new AuthError()
  if (!res.ok) throw new ApiError(res.status, await detail(res))
  return res
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  return (await request(path, init)).json() as Promise<T>
}

export async function apiText(path: string): Promise<string> {
  return (await request(path)).text()
}

export function postJson<T>(path: string, body: unknown): Promise<T> {
  return api<T>(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
}
