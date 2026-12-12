import ErrorBoundary from '../ErrorBoundary'
import { Suspense, lazy, useEffect, useState } from 'react'

const Spline = lazy(() => import('@splinetool/react-spline'))

/**
 * Keep optional WebGL content inside its own failure boundary.
 * @param {{ scene: string, className?: string }} props
 */
export function SplineScene({ scene, className }) {
  const [state, setState] = useState('loading')
  useEffect(() => {
    if (state !== 'loading') return
    const timeout = setTimeout(() => setState('unavailable'), 20000)
    return () => clearTimeout(timeout)
  }, [state])
  if (typeof WebGL2RenderingContext === 'undefined' || state === 'unavailable') return null
  return (
    <ErrorBoundary fallback={null}>
      <Suspense fallback={null}>
        <Spline scene={scene} className={className} onLoad={() => setState('ready')} />
      </Suspense>
    </ErrorBoundary>
  )
}
