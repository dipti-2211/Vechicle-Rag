import { withDeadline } from '../lib/timedFetch'
import { useEffect, useState } from 'react'
import { API_BASE_URL } from '../api/axios'

export default function ConnectionStatus() {
  const [message, setMessage] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const request = path => withDeadline(async signal => {
      const response = await fetch(API_BASE_URL + path, { cache: 'no-store', signal })
      if (!response.ok) throw new Error()
      return await response.json()
    }, controller.signal, 15000)
    let retry
    const notice = setTimeout(() => setMessage('Connecting to the Auron backend…'), 4000)
    const check = async () => {
      try {
        if ((await request('/health')).status !== 'healthy') throw new Error()
        if (!controller.signal.aborted) setMessage('')
        clearTimeout(notice)
      } catch {
        if (!controller.signal.aborted) {
          clearTimeout(notice)
          setMessage('Backend is starting or unavailable. Reconnecting…')
          retry = setTimeout(check, 8000)
        }
      }
    }
    request('/ping').catch(() => {}).finally(() => { if (!controller.signal.aborted) check() })
    return () => { controller.abort(); clearTimeout(retry); clearTimeout(notice) }
  }, [])
  return message && <div role="status" className="fixed bottom-3 left-3 z-50 rounded bg-black/80 px-3 py-2 text-xs text-white">{message}</div>
}
