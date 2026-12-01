import { useState } from 'react'
import { Copy, ExternalLink } from 'lucide-react'
import { describeError } from './api'
import type { ImageCard, ImageReview } from './api'

type Check = (imageId: string, input?: string | FormData) => Promise<void>

const sourceMessages = {
  confirmed: 'Источник подтверждён.',
  mismatch: 'Изображение на указанной странице отличается.',
  possible: 'На странице найдено похожее изображение. Точное совпадение пока не подтверждено.',
  licence_unknown: 'Изображение совпало. Условия лицензии не найдены.',
  unavailable: 'Не удалось проверить страницу или её основное изображение.',
}

function ImageResult({ card, check, canRetry, auditId }: {
  card: ImageCard, check?: Check, canRetry?: boolean, auditId: number
}) {
  const [copied, setCopied] = useState(false)
  const [busy, setBusy] = useState<'source' | 'retry' | 'evidence' | null>(null)
  const [reference, setReference] = useState(card.source_check?.url ?? '')
  const [failure, setFailure] = useState('')
  const licensed = ['keep', 'credit', 'restricted'].includes(card.status)

  async function verify(input?: string | FormData) {
    if (!card.id || !check || busy) return
    setBusy(typeof input === 'string' ? 'source' : input ? 'evidence' : 'retry')
    setFailure('')
    try {
      await check(card.id, input)
    } catch (error) {
      setFailure(describeError(error))
    } finally {
      setBusy(null)
    }
  }

  async function copyCredit() {
    if (!card.credit) return
    try {
      await navigator.clipboard.writeText(card.credit)
      setCopied(true)
    } catch {
      setCopied(false)
    }
  }

  return <article className="license-card">
    {card.image && <img src={`data:image/jpeg;base64,${card.image}`} alt="Исходное изображение" loading="lazy" />}
    {card.locations.length > 0 && <p className="license-location">{card.locations.join(' / ')}</p>}
    {card.source_check && <p role="status" className={card.source_check.status === 'confirmed' ? 'source-confirmed' : undefined}>
      {sourceMessages[card.source_check.status]}
    </p>}
    {card.source_evidence && <p role="status">Фото совпало. Сведения о документе добавлены в диагностику. Условия требуют независимой проверки.</p>}
    {card.status === 'failed' ? <p>Поиск не удалось осуществить.</p>
      : card.status === 'not_found' ? <p><strong>Совпадение не найдено.</strong></p>
      : licensed ? <>
        <p><strong>Источник лицензии:</strong> <a className="text-link" href={card.source_url} target="_blank" rel="noreferrer">
          {card.source_name}<ExternalLink size={14} aria-hidden="true" />
        </a></p>
        <p><strong>Тип лицензии:</strong> {card.license}</p>
        {card.license_url && <p><a className="text-link" href={card.license_url} target="_blank" rel="noreferrer">
          Условия использования<ExternalLink size={14} aria-hidden="true" />
        </a></p>}
        {card.author && <p><strong>Автор:</strong> {card.author}</p>}
        <p><strong>Пояснение:</strong> {card.explanation}</p>
        <p><strong>Действие:</strong> {card.action}</p>
        {card.credit && <div className="license-credit">
          <p>{card.credit}</p>
          <button type="button" className="button button-secondary button-compact" onClick={copyCredit}>
            <Copy size={15} />{copied ? 'Подпись скопирована' : 'Скопировать подпись'}
          </button>
        </div>}
      </> : <>
        <p className="license-finding"><strong>{card.headline}</strong></p>
        {card.source_url && <p>Источник совпадения · <a className="text-link" href={card.source_url} target="_blank" rel="noreferrer">{card.source_name}</a></p>}
        {card.media_url && <p>Источник совпадения · <a className="text-link" href={card.media_url} target="_blank" rel="noreferrer">{card.source_name ?? 'Совпавшее изображение'}</a></p>}
        {card.candidate_url && <p><a className="text-link" href={card.candidate_url} target="_blank" rel="noreferrer">Карточка материала для проверки</a></p>}
        {card.agreement_url && <p><a className="text-link" href={card.agreement_url} target="_blank" rel="noreferrer">Общее соглашение площадки</a></p>}
        {card.asset_id && <p><strong>Материал:</strong> {card.asset_id}</p>}
        {card.match_label && <p><strong>Совпадение:</strong> {card.match_label}</p>}
        {card.author_hint && <p><strong>Сведения об авторе:</strong> {card.author_hint} {card.author_origin && `(${card.author_origin})`}</p>}
        {card.copyright_notice && <p><strong>Уведомление о правах:</strong> {card.copyright_notice}</p>}
        {card.explanation && <p>{card.explanation}</p>}
        {card.action && <p><strong>Действие:</strong> {card.action}</p>}
      </>}
    {check && card.id && !licensed &&
      <div className="source-actions">
        {canRetry && <button className="button button-secondary button-compact" type="button" disabled={busy !== null}
          onClick={() => { void verify() }}>
          {busy === 'retry' ? 'Ищем источники…' : 'Повторить поиск'}
        </button>}
        {card.image && <details>
          <summary>Поиск по картинке в браузере</summary>
          <p>Скачайте фото, загрузите его в Google Картинки и вставьте ссылку на найденную страницу ниже.</p>
          <div className="button-group">
            <a className="button button-secondary button-compact"
              href={`/api/audits/${auditId}/images/${encodeURIComponent(card.id)}/search-image`} download>
              Скачать фото
            </a>
            <a className="button button-secondary button-compact" href="https://www.google.com/imghp"
              target="_blank" rel="noreferrer">
              Открыть Google Картинки <ExternalLink size={14} aria-hidden="true" />
            </a>
          </div>
        </details>}
        <details open={card.source_check ? true : undefined}>
          <summary>Указать ссылку на источник</summary>
          <form className="source-form" aria-busy={busy === 'source'}
            onSubmit={event => { event.preventDefault(); if (reference.trim()) void verify(reference.trim()) }}>
            <label>
              Ссылка на страницу исходного изображения
              <input type="url" value={reference} required maxLength={2048}
                onChange={event => setReference(event.target.value)} disabled={busy !== null} />
            </label>
            <button className="button button-primary" type="submit" disabled={busy !== null || !reference.trim()}>
              {busy === 'source' ? 'Проверяем источник…' : 'Проверить источник'}
            </button>
          </form>
        </details>
        {card.source_check?.status === 'unavailable' && <details>
          <summary>Предоставить оригинал и документ</summary>
          <form className="source-form" aria-busy={busy === 'evidence'}
            onSubmit={event => { event.preventDefault(); void verify(new FormData(event.currentTarget)) }}>
            <label>Исходная фотография<input type="file" name="photo" accept="image/jpeg,image/png,image/webp" required disabled={busy !== null} /></label>
            <label>Условия использования в PDF<input type="file" name="document" accept="application/pdf" required disabled={busy !== null} /></label>
            <button className="button button-secondary" type="submit" disabled={busy !== null}>
              {busy === 'evidence' ? 'Сверяем фотографию…' : 'Сверить фотографию и добавить сведения'}
            </button>
          </form>
        </details>}
        {failure && <p role="alert">{failure}</p>}
      </div>}
  </article>
}

export function ImageReviewSection({ review, check, canRetry, auditId }: {
  review: ImageReview, check?: Check, canRetry?: boolean, auditId: number
}) {
  if (!review.cards.length) return null
  return <section className="panel result-panel" aria-label="Права на изображения">
    <div className="section-heading"><h2>Права на изображения</h2></div>
    {review.cards.map((card, index) => <ImageResult key={card.id ?? index} card={card} check={check}
      canRetry={canRetry} auditId={auditId} />)}
  </section>
}
