import { API, API_SOCKET, api, apiRequest } from '../bridge/config.mjs'

export async function reuseLocalApi() {
  let response
  try {
    response = await apiRequest('/ready', { signal: AbortSignal.timeout(1500) })
  } catch (error) {
    const cause = error.cause || error
    if (API_SOCKET && cause.code === 'ENOENT') return false
    if (cause?.code === 'ECONNREFUSED' || (cause instanceof AggregateError && cause.errors.length && cause.errors.every((item) => item.code === 'ECONNREFUSED'))) return false
    throw new Error(`Could not verify the API at ${API_SOCKET || API}; no services started`, { cause: error })
  }
  try {
    if (API_SOCKET) {
      if (response.status !== 401) throw new Error('IPC API did not require authentication')
      response = await api('/ready', { signal: AbortSignal.timeout(1500) })
    } else if ([401, 404].includes(response.status)) {
      response = await apiRequest('/health', { signal: AbortSignal.timeout(1500) })
    }
    const health = await response.json()
    if (!response.ok || health.authentication_required !== true || health.status !== 'ok') throw new Error('incompatible health response')
    const schema = await (await api('/openapi.json', { signal: AbortSignal.timeout(1500) })).json()
    if (!schema.paths?.['/assistant/sessions']) throw new Error('assistant API is missing')
    return true
  } catch (error) {
    throw new Error(`An incompatible or unhealthy API is running at ${API_SOCKET || API}; check its local access key or stop it before launching this workspace`, { cause: error })
  }
}
