import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { ArrowUpRight, KeyRound, LoaderCircle, RefreshCw, ShieldCheck, SlidersHorizontal } from 'lucide-react'
import { describeError, json, request, safeHref } from './api'
import type { AiProvider, Settings } from './api'
import { Notice, PageTitle } from './ui'

type Model = { id: string, label: string }
type ModelReply = { status: string, message?: string, options?: Model[], manual_model?: boolean }

function ProviderCard({ provider, onSave }: { provider: AiProvider, onSave: (settings: Settings) => void }) {
  const id = provider.provider
  const local = id === 'ollama'
  const external = id === 'custom' || id === 'external_legacy'
  const [model, setModel] = useState(provider.model)
  const [apiKey, setApiKey] = useState('')
  const [address, setAddress] = useState(provider.base_url)
  const [label, setLabel] = useState(provider.label)
  const [structured, setStructured] = useState(provider.json_mode)
  const [compatibility, setCompatibility] = useState<boolean>()
  const canSetCompatibility = external && provider.tls_compatibility_available
    && address.trim().replace(/\/+$/, '') === 'https://api-ai.mai.ru/v1'
  const [models, setModels] = useState<Model[]>([])
  const [manual, setManual] = useState(false)
  const [advanced, setAdvanced] = useState(false)
  const [catalogReady, setCatalogReady] = useState(false)
  const [busy, setBusy] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')

  function selectAddress(value: string) {
    setAddress(value)
    setModels([])
    setCatalogReady(false)
    setManual(false)
    setModel('')
  }

  async function save(remove = false) {
    const values = remove ? { api_key: '' } : {
      model: model.trim(),
      ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
      ...(local || external ? { base_url: address.trim() } : {}),
      ...(external ? { label: label.trim(), json_mode: structured } : {}),
      ...(canSetCompatibility && compatibility !== undefined ? { tls_compatibility: compatibility } : {}),
    }
    const next = await request<Settings>(`/settings/${id}`, json('PUT', values))
    setApiKey('')
    setCompatibility(undefined)
    onSave(next)
    return next.providers.find(item => item.provider === id)
  }

  async function loadModels() {
    const result = await request<ModelReply>(`/settings/${id}/models`, { method: 'POST' })
    setManual(Boolean(result.manual_model))
    setCatalogReady(result.status === 'ok')
    const options = result.options ?? []
    setModels(options)
    if (result.status !== 'ok') {
      if (result.manual_model) {
        setAdvanced(true)
        setMessage(`${result.message ?? 'Каталог моделей недоступен.'} Укажите ID в расширенных настройках и проверьте генерацию.`)
      } else {
        setError(result.message ?? 'Не удалось получить список моделей.')
      }
      return false
    }
    if (!options.length) {
      setError('Провайдер вернул пустой список текстовых моделей.')
      return false
    }
    if (!options.some(item => item.id === model)) {
      setModel('')
      setMessage('Выберите модель из списка.')
      return false
    }
    setMessage('Список моделей обновлён.')
    return true
  }

  async function run(action: 'save' | 'remove' | 'refresh') {
    if (busy) return
    setBusy(action)
    setError('')
    setMessage('')
    try {
      if (action === 'remove') {
        await save(true)
        setModels([])
        setCatalogReady(false)
        setManual(false)
        setMessage('Ключ удалён.')
        return
      }
      const hadNewCredentials = Boolean(apiKey.trim()) || address.trim() !== provider.base_url
      const current = await save()
      if (!current) return
      if ((action === 'refresh' || !catalogReady || hadNewCredentials) && !manual) {
        const found = await loadModels()
        if (action === 'refresh' || !found) return
      } else if (action === 'refresh') {
        await loadModels()
        return
      }
      if (!current.model || !model.trim()) {
        setMessage('Выберите модель и повторите проверку.')
        return
      }
      const result = await request<{ status: string, message?: string }>(`/settings/${id}/test`, { method: 'POST' })
      if (result.status === 'ok') setMessage(result.message ?? 'Подключение работает.')
      else setError(result.message ?? 'Проверка подключения не удалась.')
    } catch (reason) {
      setError(describeError(reason))
    } finally {
      setBusy('')
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    void run('save')
  }

  return <section className="panel form-panel provider-card" aria-label={provider.label}>
    <div className="setting-heading">
      <span className="file-icon"><KeyRound size={19} /></span>
      <div>
        <h2>{provider.label}</h2>
        <p>{external ? 'OpenAI-совместимое подключение' : local ? 'Локальное подключение' : 'API провайдера'}
          {!local && ` · ${provider.has_key ? 'Ключ сохранён' : 'Ключ отсутствует'}`}
        </p>
      </div>
    </div>
    {(compatibility ?? provider.tls_compatibility) && <Notice error>
      В локальном режиме совместимости сертификат МАИ не проверяется. Ключ и документы могут быть перехвачены.
      Используйте режим только для тестовых материалов.
    </Notice>}
    <form className="key-form" autoComplete="off" onSubmit={submit}>
      <fieldset className="provider-fields" disabled={Boolean(busy)}>
        {!local && <label htmlFor={`new-api-key-${id}`}>API-ключ
          <input id={`new-api-key-${id}`} name={`tracemuse-${id}-new-api-key`} type="password"
            autoComplete="new-password" spellCheck={false} maxLength={512}
            placeholder="Введите новый ключ" value={apiKey} onChange={event => {
              if (document.activeElement === event.currentTarget) setApiKey(event.target.value)
            }} />
        </label>}
        <label htmlFor={`select-model-${id}`}>Выберите модель
          <select id={`select-model-${id}`} value={models.some(row => row.id === model) ? model : ''}
            onChange={event => setModel(event.target.value)}>
            <option value="" disabled>{models.length ? 'Выберите модель' : provider.model ? `Сохранено: ${provider.model}` : 'Загрузите список моделей'}</option>
            {models.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
          </select>
        </label>
        <button type="button" className="provider-refresh" onClick={() => void run('refresh')}>
          <RefreshCw size={17} /> Обновить список моделей
        </button>
        <button className="button button-primary provider-submit" type="submit">
          {busy === 'save' && <LoaderCircle className="spinning" size={16} />}
          Сохранить и проверить подключение
        </button>
        <details className="provider-advanced" open={advanced} onToggle={event => setAdvanced(event.currentTarget.open)}>
          <summary><SlidersHorizontal size={17} /> Расширенные настройки подключения</summary>
          {external && <label>Название подключения
            <input value={label} onChange={event => setLabel(event.target.value)} maxLength={60} />
          </label>}
          {(local || external) && <label>{local ? 'Адрес Ollama' : 'Base URL'}
            <input value={address} readOnly={id === 'external_legacy'} onChange={event => selectAddress(event.target.value)}
              placeholder={local ? 'http://127.0.0.1:11434' : 'https://example.com/v1'} maxLength={512} />
          </label>}
          {manual && <label>Идентификатор модели
            <input value={model} onChange={event => setModel(event.target.value)} maxLength={140} spellCheck={false} />
          </label>}
          {external && <label className="provider-toggle">
            <input type="checkbox" checked={structured} onChange={event => setStructured(event.target.checked)} /> Запрашивать режим JSON
          </label>}
          {canSetCompatibility && <label className="provider-toggle">
            <input type="checkbox" checked={compatibility ?? provider.tls_compatibility}
              onChange={event => setCompatibility(event.target.checked)} /> Локальный режим совместимости МАИ
          </label>}
          <div className="button-group">
            {provider.cabinet && <a className="text-link" href={provider.cabinet} target="_blank" rel="noreferrer">
              {local ? 'Сайт Ollama' : 'Кабинет API'}<ArrowUpRight size={16} />
            </a>}
            {provider.has_key && <button className="button button-quiet" type="button" onClick={() => void run('remove')}>Удалить ключ</button>}
          </div>
        </details>
      </fieldset>
    </form>
    {message && <Notice>{message}</Notice>}
    {error && <Notice error>{error}</Notice>}
  </section>
}

function SearchDiagnostics({ readiness }: { readiness: Settings['search'] }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [checks, setChecks] = useState<{ name: string, status: string, message: string }[]>([])
  async function run() {
    setBusy(true)
    setError('')
    try {
      const result = await request<{ checks: typeof checks }>('/settings/search-diagnostics', { method: 'POST' })
      setChecks(result.checks)
    } catch (reason) {
      setError(describeError(reason))
    } finally {
      setBusy(false)
    }
  }
  return <details className="panel form-panel provider-advanced">
    <summary>Диагностика поиска</summary>
    {readiness && <ul className="bullet-list">
      <li>OCR · {readiness.ocr.status === 'ready' ? 'русский и английский доступны'
        : readiness.ocr.status === 'language_missing' ? `нужны языки ${readiness.ocr.missing.join(', ')}` : 'требуется проверка Tesseract'}</li>
      <li>ExifTool · {readiness.exiftool ? 'доступен' : 'не найден'}</li>
      <li>Google Lens · {readiness.lens ? 'окружение найдено' : 'окружение отсутствует'}</li>
      {Object.entries(readiness.optional_keys).map(([name, configured]) => <li key={name}>{name} · {configured ? 'есть ключ' : 'ключ не задан'}</li>)}
    </ul>}
    <p className="muted">Для проверки Яндекса и Lens отправляется тестовое изображение.</p>
    <button className="button button-secondary" type="button" disabled={busy} onClick={() => void run()}>
      {busy ? 'Проверяем компоненты…' : 'Проверить доступность компонентов'}
    </button>
    {error && <Notice error>{error}</Notice>}
    {checks.length > 0 && <ul className="bullet-list">{checks.map(item =>
      <li key={item.name}><strong>{item.name}</strong> · {item.message}</li>)}</ul>}
  </details>
}

export function SettingsPage() {
  const [settings, setSettings] = useState<Settings>()
  const [error, setError] = useState('')
  const [switching, setSwitching] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    request<Settings>('/settings', { signal: controller.signal }).then(setSettings).catch(reason => {
      if (!controller.signal.aborted) setError(describeError(reason))
    })
    return () => controller.abort()
  }, [])

  async function choose(provider: string) {
    setSwitching(true)
    setError('')
    try {
      setSettings(await request<Settings>('/settings/active', json('PUT', { provider })))
    } catch (reason) {
      setError(describeError(reason))
    } finally {
      setSwitching(false)
    }
  }

  return <>
    <PageTitle title="Настройки" description="Подключение искусственного интеллекта" />
    {error && <Notice error>{error}</Notice>}
    {settings && <div className="provider-layout">
      <section className="panel form-panel provider-choice">
        <label htmlFor="active-provider">Активный провайдер ИИ</label>
        <select id="active-provider" disabled={switching || settings.provider_override}
          value={settings.active_provider} onChange={event => void choose(event.target.value)}>
          <option value="off">ИИ выключен</option>
          {settings.providers.map(provider => <option key={provider.provider} value={provider.provider}>{provider.label}</option>)}
        </select>
        {settings.provider_override && <small className="muted">Подключение задано при запуске через AI_PROVIDER.</small>}
      </section>
      {settings.ai && <ProviderCard key={settings.ai.provider} provider={settings.ai} onSave={setSettings} />}
      <SearchDiagnostics readiness={settings.search} />
      {settings.legal_registries.length > 0 && <details className="panel form-panel provider-advanced">
        <summary><ShieldCheck size={17} /> Официальные реестры</summary>
        <ul className="registry-directory">
          {settings.legal_registries.map(registry => <li key={registry.url}>
            <a className="text-link" href={safeHref(registry.url)} target="_blank" rel="noreferrer">{registry.title}<ArrowUpRight size={15} /></a>
          </li>)}
        </ul>
      </details>}
    </div>}
  </>
}
