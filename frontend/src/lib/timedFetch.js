/** Tie a deadline and the caller's cancellation signal to one operation. */
export async function withDeadline(operation, parent, timeoutMs) {
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (parent?.aborted) abort()
  parent?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(abort, timeoutMs)
  try {
    return await operation(controller.signal)
  } finally {
    clearTimeout(timer)
    parent?.removeEventListener('abort', abort)
  }
}

export function timedFetch(input, init = {}) {
  return withDeadline(signal => fetch(input, { ...init, signal }), init.signal, 20000)
}
