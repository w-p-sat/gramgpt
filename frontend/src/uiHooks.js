import { useEffect } from 'react'

/** Попереджає браузером перед закриттям або перезавантаженням сторінки з незбереженими змінами. */
export function useUnsavedWarning(active) {
  useEffect(() => {
    if (!active) return
    const warn = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [active])
}
