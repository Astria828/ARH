import { useEffect, useRef, type ReactNode } from 'react'
import { AlertCircle, X } from 'lucide-react'

export function Notice({ children, error = false }: { children: ReactNode; error?: boolean }) {
  return <div className={error ? 'notice danger' : 'notice'} role={error ? 'alert' : 'status'}>
    {error && <AlertCircle size={16} />}{children}
  </div>
}

export function Dialog({ title, children, close }: { title: string; children: ReactNode; close: () => void }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    return () => dialog?.close()
  }, [])
  return <dialog ref={ref} className="dialog" aria-labelledby="dialog-title" onCancel={(event) => {
    event.preventDefault()
    close()
  }}>
    <div className="dialog-head"><h2 id="dialog-title">{title}</h2><button className="icon" aria-label="关闭" onClick={close}><X size={18} /></button></div>
    {children}
  </dialog>
}
