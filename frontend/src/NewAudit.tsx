import { useEffect, useRef, useState } from 'react'
import type { DragEvent, FormEvent } from 'react'
import { ArrowDownToLine, ArrowRight, FileText, Globe2, LoaderCircle, LockKeyhole, ScanLine, Upload, X } from 'lucide-react'
import { describeError, formatSize, request } from './api'
import type { AuditOptions, AuditSummary, Settings, UploadResult } from './api'
import { Notice, PageTitle } from './ui'
import { supabase, RENDER_API_URL } from './supabaseClient'

export const localOptions: AuditOptions = { online_search: false, ai_analysis: false, intended_use: 'commercial' }
const allowedExtensions = new Set(['pdf', 'docx', 'pptx', 'html', 'htm', 'png', 'jpg', 'jpeg', 'webp', 'svg', 'zip'])

export function AuditConsent({ value, onChange, disabled = false }: {
  value: AuditOptions
  onChange: (value: AuditOptions) => void
  disabled?: boolean
}) {
  const [settings, setSettings] = useState<Settings>()
  const provider = settings?.ai
  useEffect(() => {
    const controller = new AbortController()
    // Ошибка проигнорируется, если локальный бэкенд выключен. 
    // Это нормально, так как настройки ИИ теперь задаются в TraceMuse локально.
    request<Settings>('/settings', { signal: controller.signal }).then(setSettings).catch(() => {})
    return () => controller.abort()
  }, [])

  return <fieldset className="consent" disabled={disabled}>
    <legend>Параметры проверки</legend>
    <p>Для каждого изображения TraceMuse покажет, можно ли использовать его в коммерческом материале и какие условия действуют при изменении.</p>
    <h3>Внешние сервисы</h3>
    <p>Включайте эти параметры, если согласны передать указанные данные. При выключенных параметрах файл обрабатывается локально.</p>
    <label className="consent-choice">
      <input type="checkbox" checked={value.online_search} onChange={event => onChange({ ...value,
        online_search: event.target.checked,
        reverse_search: event.target.checked,
      })} />
      <Globe2 size={18} />
      <span><strong>Поиск источников онлайн</strong><small>TraceMuse проверяет ссылки и отправляет поисковые фразы в Wikimedia Commons и подключённые каталоги.{provider?.configured && ` При включении анализа ИИ получатель текстового контекста: ${provider.label}.`}</small></span>
    </label>
    <label className="consent-choice">
      <input type="checkbox" checked={value.reverse_search ?? value.online_search} disabled={!value.online_search} onChange={event => onChange({ ...value, reverse_search: event.target.checked })} />
      <ScanLine size={18} />
      <span><strong>Обратный поиск изображений</strong><small>Отправляет изображения или уменьшенные копии в Яндекс, Google Lens и подключённые Adobe Stock или SauceNAO.</small>
      </span>
    </label>
    {provider?.configured && <label className="consent-choice">
      <input type="checkbox" checked={value.ai_analysis} onChange={event => onChange({ ...value, ai_analysis: event.target.checked })} />
      <ScanLine size={18} />
      <span><strong>Анализ ИИ</strong><small>{provider.label}{(provider.provider === 'custom' || provider.provider === 'external_legacy') ? ` (${provider.base_url})` : ''} получит текстовый контекст и сможет предложить запросы для поиска оригинала.</small></span>
    </label>}
  </fieldset>
}

export function NewAudit({ maxUploadMb, maxFiles = 10, onOpen }: {
  maxUploadMb?: number
  maxFiles?: number
  onOpen: (id: string | number) => void // Изменено на string | number из-за UUID
}) {
  const picker = useRef<HTMLInputElement>(null)
  const sourcePicker = useRef<HTMLInputElement>(null)
  const [files, setFiles] = useState<File[]>([])
  const [reference, setReference] = useState<File>()
  const [over, setOver] = useState(false)
  const [options, setOptions] = useState(localOptions)
  const [busy, setBusy] = useState(false)
  const [issues, setIssues] = useState<string[]>([])
  const [created, setCreated] = useState<AuditSummary[]>([])
  const [statusMessage, setStatusMessage] = useState('')

  function addFiles(incoming: File[]) {
    if (busy) return
    const problems: string[] = []
    const accepted = incoming.filter(file => {
      const ext = file.name.split('.').at(-1)?.toLowerCase() ?? ''
      if (!allowedExtensions.has(ext)) {
        problems.push(`${file.name} — неподдерживаемый формат.`)
        return false
      }
      if (!file.size) {
        problems.push(`${file.name} — пустой файл.`)
        return false
      }
      if (maxUploadMb && file.size > maxUploadMb * 1048576) {
        problems.push(`${file.name} — размер больше ${maxUploadMb} МБ.`)
        return false
      }
      return true
    })
    setIssues(problems)
    setFiles(current => {
      const next = [...current]
      for (const file of accepted) {
        if (!next.some(item => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified)) next.push(file)
      }
      return next
    })
  }

  function handleDrop(event: DragEvent) {
    event.preventDefault()
    setOver(false)
    addFiles(Array.from(event.dataTransfer.files))
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!files.length || busy) return

    setBusy(true)
    setIssues([])
    setCreated([])

    // Для бета-версии мы берем только ПЕРВЫЙ файл, так как наш API на Render 
    // сейчас настроен на прием одного файла за раз.
    const fileToUpload = files[0] 

    try {
      setStatusMessage('Отправка файла в облако...')
      const formData = new FormData()
      formData.append('file', fileToUpload)

      const response = await fetch(RENDER_API_URL, {
        method: 'POST',
        body: formData
      })
      
      if (!response.ok) throw new Error('Ошибка при загрузке файла на сервер Render')
      const { task_id } = await response.json()

      setStatusMessage('Файл в очереди. Локальный воркер обрабатывает...')

      // Начинаем опрос статуса в Supabase
      const checkStatus = setInterval(async () => {
        const { data, error } = await supabase
          .from('tracemuse_tasks')
          .select('*')
          .eq('id', task_id)
          .single()

        if (error) {
          clearInterval(checkStatus)
          setIssues([describeError(error)])
          setBusy(false)
          return
        }

        if (data.status === 'processing') {
          setStatusMessage('Воркер анализирует изображения и ищет источники...')
        } else if (data.status === 'done') {
          clearInterval(checkStatus)
          setBusy(false)
          setFiles([])
          
          const mockResult: AuditSummary = {
            id: task_id,
            filename: data.file_name,
            status: 'completed',
            created_at: data.created_at,
            risk_level: data.result_json?.result?.assessment?.level || data.result_json?.assessment?.level || 'unknown'
          }
          setCreated([mockResult])
          
          // Автоматический переход к результатам
          onOpen(task_id) 
          
        } else if (data.status === 'error') {
          clearInterval(checkStatus)
          setIssues([data.error_message || 'Ошибка воркера'])
          setBusy(false)
        }
      }, 3000)

    } catch (error) {
      setIssues([describeError(error)])
      setBusy(false)
    }
  }

  return <>
    <PageTitle title="Новая проверка" description="Добавьте файлы, чтобы извлечь факты о материале и собрать отчёт." />
    <form className="form-grid" onSubmit={submit} aria-busy={busy}>
      <section className="panel form-panel" aria-label="Файлы для проверки">
        <div className="section-heading"><h2>Материалы</h2>{files.length > 0 && <span className="muted">Выбрано {files.length}</span>}</div>
        <div className={`dropzone ${over ? 'dragging' : ''}`} onDragEnter={event => { event.preventDefault(); setOver(true) }}
          onDragOver={event => event.preventDefault()}
          onDragLeave={event => { if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) setOver(false) }}
          onDrop={handleDrop}>
          <span className="drop-icon"><Upload size={25} strokeWidth={1.7} /></span>
          <strong>Перетащите файлы сюда</strong>
          <p>PDF, DOCX, PPTX, HTML, PNG, JPG, WEBP, SVG и ZIP</p>
          <button className="button button-secondary" type="button" onClick={() => picker.current?.click()} disabled={busy}>Выбрать файлы</button>
          <input ref={picker} id="audit-files" aria-label="Выбрать файлы" type="file" hidden multiple
            accept=".pdf,.docx,.pptx,.html,.htm,.png,.jpg,.jpeg,.webp,.svg,.zip" onChange={event => {
              addFiles(Array.from(event.currentTarget.files ?? []))
              event.currentTarget.value = ''
            }} disabled={busy} />
          <small>До {maxFiles} файлов{maxUploadMb ? ` · До ${maxUploadMb} МБ суммарно` : ''}</small>
        </div>

        {files.length > 0 && <ul className="selection-list">
          {files.map((file, index) => <li key={`${file.name}-${file.lastModified}-${file.size}`}>
            <span className="file-icon"><FileText size={18} /></span>
            <span className="file-label"><strong>{file.name}</strong><small>{formatSize(file.size)}</small></span>
            <button className="icon-button" type="button" aria-label={`Убрать ${file.name}`} onClick={() => setFiles(current => current.filter((_, position) => position !== index))} disabled={busy}><X size={18} /></button>
          </li>)}
        </ul>}
        
        {issues.length > 0 && <Notice error><ul className="messages">{issues.map((issue, index) => <li key={index}>{issue}</li>)}</ul></Notice>}
        
        {created.length > 0 && <div className="upload-results">
          <h3>Проверки готовы</h3>
          <ul>{created.map(audit => <li key={audit.id}><a className="text-link" href={`#/audits/${audit.id}`}>{audit.filename}<ArrowRight size={15} /></a></li>)}</ul>
          <a className="button button-secondary" href="#/history">Открыть историю</a>
        </div>}
      </section>

      <section className="panel form-panel audit-options" aria-label="Условия проверки">
        <AuditConsent value={options} onChange={setOptions} disabled={busy} />
        <p className="privacy"><LockKeyhole size={17} /> Исходные файлы отправляются в облако для асинхронной проверки.</p>
        
        {busy && (
          <div aria-live="polite" className="source-selection">
            <div>
              <strong>{statusMessage}</strong>
              <p className="muted">Это может занять несколько минут. Не закрывайте страницу.</p>
            </div>
          </div>
        )}

        <button className="button button-primary submit-button" type="submit" disabled={busy || !files.length}>
          {busy ? <LoaderCircle className="spinning" size={18} /> : <ArrowRight size={18} />}
          {busy ? 'Выполняется проверка…' : 'Проверить материалы'}
        </button>
      </section>
    </form>
  </>
}