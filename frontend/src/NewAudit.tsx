import { useEffect, useRef, useState } from 'react'
import type { DragEvent, FormEvent } from 'react'
import { ArrowDownToLine, ArrowRight, FileText, Globe2, LoaderCircle, LockKeyhole, ScanLine, Upload, X } from 'lucide-react'
import { describeError, formatSize, request } from './api'
import type { AuditOptions, AuditProgress, AuditSummary, Settings, UploadResult } from './api'
import { Notice, PageTitle } from './ui'

export const localOptions: AuditOptions = { online_search: false, ai_analysis: false, intended_use: 'commercial' }
const allowedExtensions = new Set(['pdf', 'docx', 'pptx', 'html', 'htm', 'png', 'jpg', 'jpeg', 'webp', 'svg', 'zip'])
const progressStorageKey = 'tracemuse.audit-progress'
const progressPhases: Record<string, string> = {
  upload: 'Загрузка файлов', reference: 'Чтение презентации со ссылками', extraction: 'Извлечение изображений',
  links: 'Проверка предоставленных ссылок', images: 'Поиск источников', ai: 'Уточнение поисковых запросов',
  report: 'Формирование отчёта', done: 'Проверка завершена',
}
const imageStages: Record<string, string> = {
  cache: 'Кеш', metadata: 'Метаданные', commons: 'Wikimedia Commons', ocr: 'OCR', yandex: 'Яндекс',
  text: 'Поиск по тексту', catalogs: 'Каталоги', adobe: 'Adobe Stock', lens: 'Google Lens',
  saucenao: 'SauceNAO', ai: 'Поиск по запросам ИИ',
}

export function AuditConsent({ value, onChange, disabled = false }: {
  value: AuditOptions
  onChange: (value: AuditOptions) => void
  disabled?: boolean
}) {
  const [settings, setSettings] = useState<Settings>()
  const provider = settings?.ai
  useEffect(() => {
    const controller = new AbortController()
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
  onOpen: (id: number) => void
}) {
  const picker = useRef<HTMLInputElement>(null)
  const sourcePicker = useRef<HTMLInputElement>(null)
  const [files, setFiles] = useState<File[]>([])
  const [reference, setReference] = useState<File>()
  const [over, setOver] = useState(false)
  const [options, setOptions] = useState(localOptions)
  const [trackingId, setTrackingId] = useState(() => sessionStorage.getItem(progressStorageKey) ?? '')
  const restoredId = useRef(trackingId)
  const [busy, setBusy] = useState(Boolean(trackingId))
  const [progress, setProgress] = useState<AuditProgress>()
  const [issues, setIssues] = useState<string[]>([])
  const [created, setCreated] = useState<AuditSummary[]>([])
  const mounted = useRef(false)
  const openAudit = useRef(onOpen)

  useEffect(() => { openAudit.current = onOpen }, [onOpen])
  useEffect(() => {
    mounted.current = true
    const leaving = () => { mounted.current = false }
    const returning = () => { mounted.current = true }
    window.addEventListener('pagehide', leaving)
    window.addEventListener('pageshow', returning)
    return () => {
      leaving()
      window.removeEventListener('pagehide', leaving)
      window.removeEventListener('pageshow', returning)
    }
  }, [])

  useEffect(() => {
    if (!trackingId) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let missing = 0
    const restored = restoredId.current === trackingId
    function stop() {
      sessionStorage.removeItem(progressStorageKey)
      setTrackingId('')
      setBusy(false)
    }
    async function poll() {
      try {
        const response = await fetch(`/api/audit-progress/${trackingId}`, { signal: controller.signal })
        if (response.ok) {
          const current = await response.json() as AuditProgress
          if (controller.signal.aborted) return
          setProgress(current)
          if (current.status !== 'running') {
            if (restored) {
              if (current.result) {
                const errors = current.result.errors ?? []
                setCreated(current.result.items)
                setIssues(errors.map(item => `${item.filename} — ${item.message}`))
                if (!errors.length && current.result.items.length === 1) openAudit.current(current.result.items[0].id)
              } else {
                setIssues([current.message ?? 'Не удалось завершить проверку.'])
              }
              stop()
            }
            return
          }
        } else if (response.status === 404 && restored && ++missing >= 5) {
          setIssues(['Активная проверка не найдена. Готовый отчёт доступен в истории.'])
          stop()
          return
        }
      } catch {
        // The upload can continue while the status endpoint is temporarily unreachable.
      }
      if (!controller.signal.aborted) timer = setTimeout(() => { void poll() }, 1200)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [trackingId])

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
    if (files.length > maxFiles) {
      setIssues([`За один раз можно проверить до ${maxFiles} файлов.`])
      return
    }
    const sourceFile = options.online_search ? reference : undefined
    if (maxUploadMb && files.reduce((total, file) => total + file.size, sourceFile?.size ?? 0) > maxUploadMb * 1048576) {
      setIssues([`Общий размер файлов превышает ${maxUploadMb} МБ. Уберите часть файлов и запустите отдельную проверку.`])
      return
    }
    const data = new FormData()
    files.forEach(file => data.append('files', file))
    if (sourceFile) data.append('reference', sourceFile)
    data.append('online_search', String(options.online_search))
    data.append('ai_analysis', String(options.ai_analysis))
    if (options.reverse_search !== undefined) data.append('reverse_search', String(options.reverse_search))
    if (options.intended_use) data.append('intended_use', options.intended_use)
    setBusy(true)
    const identity = crypto.randomUUID()
    sessionStorage.setItem(progressStorageKey, identity)
    setTrackingId(identity)
    setProgress(undefined)
    setIssues([])
    setCreated([])
    try {
      const response = await request<UploadResult>('/audits', {
        method: 'POST', body: data, headers: { 'X-TraceMuse-Progress': identity },
      }, (status, body) => {
        if (status !== 422 || !body || typeof body !== 'object') return false
        return 'items' in body && Array.isArray(body.items) && 'errors' in body && Array.isArray(body.errors)
      })
      if (!mounted.current) return
      const errors = response.errors ?? []
      setIssues(errors.map(item => `${item.filename} — ${item.message}`))
      setCreated(response.items)
      if (response.items.length) {
        if (!errors.length) {
          setFiles([])
          setReference(undefined)
        }
        else setFiles(current => current.filter(file => errors.some(error => file.name === error.filename)))
      }
      if (!errors.length && response.items.length === 1 && window.location.hash === '#/new') onOpen(response.items[0].id)
    } catch (error) {
      if (mounted.current) setIssues([describeError(error)])
    } finally {
      if (mounted.current) {
        sessionStorage.removeItem(progressStorageKey)
        setTrackingId('')
        setBusy(false)
      }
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
        {options.online_search && <div className="source-upload">
          <strong>Есть версия со ссылками на источники?</strong>
          <p className="muted">Добавьте её отдельно. TraceMuse сверит изображения с найденными в ней ссылками.</p>
          <button className="button button-secondary" type="button" disabled={busy} onClick={() => sourcePicker.current?.click()}>
            {reference ? 'Выбрать другую презентацию' : 'Добавить PPTX со ссылками'}
          </button>
          <input ref={sourcePicker} id="audit-reference" aria-label="Презентация со ссылками на источники" type="file" hidden
            accept=".pptx" disabled={busy} onChange={event => {
              const file = event.currentTarget.files?.[0]
              event.currentTarget.value = ''
              if (!file) return
              if (!file.size || !file.name.toLowerCase().endsWith('.pptx')) {
                setIssues(['Выберите непустую презентацию со ссылками в формате PPTX.'])
                return
              }
              setIssues([])
              setReference(file)
            }} />
          {reference && <div className="source-selection"><span>{reference.name}</span>
            <button className="icon-button" type="button" aria-label="Убрать презентацию со ссылками" disabled={busy}
              onClick={() => setReference(undefined)}><X size={16} /></button></div>}
        </div>}
        {issues.length > 0 && <Notice error><ul className="messages">{issues.map((issue, index) => <li key={index}>{issue}</li>)}</ul></Notice>}
        {created.length > 0 && <div className="upload-results">
          <h3>{issues.length ? 'Пакет проверен частично' : 'Проверки готовы'}</h3>
          {created[0].batch_id && <a className="button button-primary" href={`/api/batches/${created[0].batch_id}/report.pdf`} download>
            <ArrowDownToLine size={17} /> Скачать общий PDF
          </a>}
          <ul>{created.map(audit => <li key={audit.id}><a className="text-link" href={`#/audits/${audit.id}`}>{audit.filename}<ArrowRight size={15} /></a></li>)}</ul>
          <a className="button button-secondary" href="#/history">Открыть историю</a>
        </div>}
      </section>

      <section className="panel form-panel audit-options" aria-label="Условия проверки">
        <AuditConsent value={options} onChange={setOptions} disabled={busy} />
        <p className="privacy"><LockKeyhole size={17} /> Исходные файлы сохраняются локально, чтобы проверку можно было повторить.</p>
        {busy && progress && <div aria-live="polite" className="source-selection">
          <div>
            <strong>{progressPhases[progress.phase] ?? 'Выполняется проверка'}</strong>
            {progress.file_number > 0 && <p className="muted">Файл {progress.file_number} из {progress.files} · {progress.filename}</p>}
            {progress.detected > 0 && <>
              <progress value={progress.completed} max={progress.detected} aria-label="Проверенные изображения" />
              <p>Проверено {progress.completed} из {progress.detected} · Активно {progress.active.length}</p>
              <p className="muted">Условия установлены у {progress.confirmed} · Совпадения без условий {progress.matched_without_terms ?? 0} · Неполные проверки {progress.incomplete ?? 0}</p>
            </>}
            {progress.active.length > 0 && <p className="muted">{[...new Set(progress.active.map(stage => imageStages[stage] ?? stage))].join(' · ')}</p>}
            {(progress.links.processed > 0 || progress.links.pending > 0) && <p className="muted">
              Ссылок обработано {progress.links.processed} · Осталось {progress.links.pending}
            </p>}
            <p className="muted">Прошло {progress.seconds} с</p>
          </div>
        </div>}
        <button className="button button-primary submit-button" type="submit" disabled={busy || !files.length}>
          {busy ? <LoaderCircle className="spinning" size={18} /> : <ArrowRight size={18} />}
          {busy ? 'Выполняется проверка…' : 'Проверить материалы'}
        </button>
      </section>
    </form>
  </>
}
