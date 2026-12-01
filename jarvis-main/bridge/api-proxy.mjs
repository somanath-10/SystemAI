import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { apiRequest, OPERATION_TIMEOUT_MS, validAccessKey } from './config.mjs'

const routes = new Map([
  ['GET', /^\/(?:auth\/check|(?:browser|desktop|inference)\/status|monitor\/(?:rules|status)|events|approvals\/approval_[a-f0-9]+|tasks(?:\/task_[a-zA-Z0-9_-]+(?:\/(?:cost|skill-candidate))?)?)$/],
  ['POST', /^\/(?:tasks\/(?:developer-diagnosis|browser|desktop|desktop-observation)|monitor\/rules(?:\/rule_[a-f0-9]+\/state)?|tasks\/task_[a-zA-Z0-9_-]+\/(?:approval|pause|resume|cancel|take-control|memory(?:\/search)?|skill-candidate\/review|inference\/(?:route|generate|openai)))$/],
  ['DELETE', /^\/tasks\/task_[a-zA-Z0-9_-]+\/memory\/mem_[a-f0-9]+$/],
])
const BODY_LIMIT = 8 * 1024 * 1024

export async function proxyUiApi(req, res, cors) {
  const [pathname] = req.url.slice(4).split('?')
  const reply = (status, detail) => {
    res.writeHead(status, { ...cors, 'content-type': 'application/json', 'cache-control': 'no-store' })
    res.end(JSON.stringify({ detail }))
  }
  const authorization = req.headers.authorization
  const token = authorization?.startsWith('Bearer ') ? authorization.slice(7) : null
  if (!validAccessKey(token)) return reply(401, 'Local access key required')
  if (!routes.get(req.method)?.test(pathname)) return reply(404, 'Workspace API route not found')
  if (req.method !== 'GET' && !req.headers.origin) return reply(403, 'Workspace origin required')
  if (Number(req.headers['content-length']) > BODY_LIMIT) {
    res.setHeader('connection', 'close')
    return reply(413, 'Workspace request is too large')
  }

  const headers = { authorization: `Bearer ${token}` }
  if (req.headers['content-type']) headers['content-type'] = req.headers['content-type']
  if (req.headers.origin) headers.origin = req.headers.origin
  const chunks = []
  let size = 0
  for await (const chunk of req.iterator({ destroyOnReturn: false })) {
    size += chunk.length
    if (size > BODY_LIMIT) {
      res.setHeader('connection', 'close')
      return reply(413, 'Workspace request is too large')
    }
    chunks.push(chunk)
  }

  const abort = new AbortController()
  res.once('close', () => abort.abort())
  let upstream
  try {
    upstream = await apiRequest(req.url.slice(4), {
      method: req.method, headers, body: size ? Buffer.concat(chunks, size) : undefined,
      signal: AbortSignal.any([abort.signal, AbortSignal.timeout(OPERATION_TIMEOUT_MS)]),
    })
  } catch {
    if (!res.destroyed) reply(503, 'Local IPC API is unavailable')
    return
  }
  res.writeHead(upstream.status, { ...cors, 'content-type': upstream.headers.get('content-type') || 'application/json',
    'cache-control': 'no-store' })
  if (upstream.body) await pipeline(Readable.fromWeb(upstream.body), res)
  else res.end()
}
