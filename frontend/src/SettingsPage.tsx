import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { ArrowUpRight, KeyRound, LoaderCircle, RadioTower, ShieldCheck } from 'lucide-react'
import { describeError, json, request, safeHref } from './api'
import type { AiProvider, Settings } from './api'
import { Notice, PageTitle } from './ui'

function ProviderCard({ provider, onSave }: { provider: AiProvider, onSave: (settings: Settings) => void }) {
  const id = provider.provider
  const local = id === 'ollama'
  const custom = id === 'custom'
  const [model, setModel] = useState(provider.model)
  const [apiKey, setApiKey] = useState('')
  const [address, setAddress] = useState(provider.base_url)
  const [label, setLabel] = useState(provider.label)
  const [structured, setStructured] = useState(provider.json_mode)
  const [models, setModels] = useState<string[]>([])
  const [busy, setBusy] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')

  async function run(action: 'save' | 'remove' | 'test' | 'models') {
    if (busy) return
    setBusy(action)
    setError('')
    setMessage('')
    try {
      if (action === 'test' || action === 'models') {
        const result = await request<{ status: string, message?: string, models?: string[] }>(
          `/settings/${id}/${action}`, { method: 'POST' },
        )
        if (result.status !== 'ok') {
          setError(result.message || 'Запрос к провайдеру не удался.')
        } else if (action === 'models') {
          setModels(result.models ?? [])
          setMessage(result.models?.length ? 'Список моделей обновлён.' : 'Провайдер вернул пустой список моделей.')
        } else {
          setMessage(result.message ?? 'Подключение работает.')
        }
      } else {
        const values = action === 'remove' ? { api_key: '' } : {
          model: model.trim(),
          ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
          ...(local || custom ? { base_url: address } : {}),
          ...(custom ? { label, json_mode: structured } : {}),
        }
        const settings = await request<Settings>(`/settings/${id}`, json('PUT', values))
        onSave(settings)
        setApiKey('')
        setMessage(action === 'remove' ? 'Ключ удалён.' : 'Настройки сохранены.')
      }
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

  return <section className="panel form-panel">
    <div className="setting-heading">
      <span className="file-icon"><KeyRound size={19} /></span>
      <div>
        <h2>{provider.label}</h2>
        <p>{local ? 'Локальное подключение' : provider.has_key ? 'Ключ сохранён' : 'Ключ отсутствует'}</p>
      </div>
    </div>
    {provider.cabinet && <a className="text-link" href={provider.cabinet} target="_blank" rel="noreferrer">
      {local ? 'Сайт Ollama' : 'Кабинет API'}<ArrowUpRight size={16} />
    </a>}
    <form className="key-form" onSubmit={submit}>
      {custom && <label>Название подключения
        <input value={label} onChange={event => setLabel(event.target.value)} maxLength={60} />
      </label>}
      {(local || custom) && <label>{local ? 'Адрес Ollama' : 'Base URL'}
        <input value={address} onChange={event => setAddress(event.target.value)} placeholder={local ? 'http://127.0.0.1:11434' : 'https://example.com/v1'} maxLength={512} />
      </label>}
      {!local && <label>{custom ? 'API-ключ, если требуется' : 'API-ключ'}
        <input type="password" autoComplete="off" spellCheck={false} maxLength={512}
          placeholder="Введите новый ключ" value={apiKey} onChange={event => setApiKey(event.target.value)} />
      </label>}
      <label>Идентификатор модели
        <input list={`models-${id}`} value={model} onChange={event => setModel(event.target.value)}
          maxLength={140} placeholder="Выберите или введите модель" spellCheck={false} />
        <datalist id={`models-${id}`}>{models.map(item => <option key={item} value={item} />)}</datalist>
      </label>
      {custom && <label className="provider-toggle">
        <input type="checkbox" checked={structured} onChange={event => setStructured(event.target.checked)} /> Запрашивать режим JSON
      </label>}
      <div className="button-group">
        <button className="button button-primary" disabled={Boolean(busy)}>Сохранить</button>
        <button className="button button-secondary" type="button" disabled={Boolean(busy) || !provider.base_url || (provider.requires_key && !provider.has_key)}
          onClick={() => void run('models')}>Получить модели</button>
        <button className="button button-secondary" type="button" disabled={Boolean(busy) || !provider.configured}
          onClick={() => void run('test')}><RadioTower size={16} />Проверить подключение</button>
        {provider.has_key && <button className="button button-quiet" type="button" disabled={Boolean(busy)}
          onClick={() => void run('remove')}>Удалить ключ</button>}
        {busy && <LoaderCircle className="spinning" size={16} role="status" aria-label="Выполняем запрос" />}
      </div>
    </form>
    {message && <Notice>{message}</Notice>}
    {error && <Notice error>{error}</Notice>}
  </section>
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
    <PageTitle title="Настройки" description="Подключение ИИ. Поиск лицензий работает без ключа ИИ." />
    {error && <Notice error>{error}</Notice>}
    {settings && <>
      <section className="panel form-panel provider-choice">
        <label htmlFor="active-provider">Активный провайдер ИИ</label>
        <select id="active-provider" disabled={switching} value={settings.active_provider} onChange={event => void choose(event.target.value)}>
          <option value="off">ИИ выключен</option>
          {settings.providers.map(provider => <option key={provider.provider} value={provider.provider}>{provider.label}</option>)}
        </select>
      </section>
      <div className="settings-grid">
        {settings.providers.map(provider => <ProviderCard key={provider.provider} provider={provider} onSave={setSettings} />)}
      </div>
      {settings.legal_registries.length > 0 && <section className="panel form-panel">
        <div className="setting-heading"><span className="file-icon"><ShieldCheck size={19} /></span>
          <h2>Официальные реестры</h2>
        </div>
        <ul className="registry-directory">
          {settings.legal_registries.map(registry => <li key={registry.url}>
            <a className="text-link" href={safeHref(registry.url)} target="_blank" rel="noreferrer">{registry.title}<ArrowUpRight size={15} /></a>
          </li>)}
        </ul>
      </section>}
    </>}
  </>
}
