import { useState } from 'react'
import { Copy, ExternalLink } from 'lucide-react'
import { describeError } from './api'
import type { ImageCard, ImageReview } from './api'

type Retry = (imageId: string, reference: string) => Promise<void>

function ImageResult({ card, retry }: { card: ImageCard, retry?: Retry }) {
  const [copied, setCopied] = useState(false)
  const [searching, setSearching] = useState(false)
  const [reference, setReference] = useState('')
  const [failure, setFailure] = useState('')

  async function rerun() {
    if (!card.id || !retry) return
    setSearching(true)
    setFailure('')
    try {
      await retry(card.id, reference.trim())
    } catch (error) {
      setFailure(describeError(error))
    } finally {
      setSearching(false)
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
    {card.status === 'failed' ? <p>Поиск не удалось осуществить.</p>
      : card.status === 'not_found' ? <p><strong>Источник лицензии:</strong> Не найден.</p>
      : <>
        <p><strong>Источник лицензии:</strong> <a className="text-link" href={card.source_url} target="_blank" rel="noreferrer">
          {card.source_name}<ExternalLink size={14} aria-hidden="true" />
        </a></p>
        <p><strong>Тип лицензии:</strong> {card.license}</p>
        <p><strong>Пояснение:</strong> {card.explanation}</p>
        <p><strong>Действие:</strong> {card.action}</p>
        {card.credit && <div className="license-credit">
          <p>{card.credit}</p>
          <button type="button" className="button button-secondary button-compact" onClick={copyCredit}>
            <Copy size={15} />{copied ? 'Подпись скопирована' : 'Скопировать подпись'}
          </button>
        </div>}
      </>}
    {retry && card.id && (card.status === 'failed' || card.status === 'not_found') &&
      <form onSubmit={event => { event.preventDefault(); void rerun() }} aria-busy={searching}>
        <p><button className="button button-secondary button-compact" type="submit" disabled={searching}>
          {searching ? 'Ищем источники…' : 'Повторить поиск'}
        </button></p>
        <details>
          <summary>Указать ссылку на источник</summary>
          <label>Страница изображения <input type="url" value={reference}
            onChange={event => setReference(event.target.value)} disabled={searching} /></label>
        </details>
        {failure && <p role="alert">{failure}</p>}
      </form>}
  </article>
}

export function ImageReviewSection({ review, retry }: { review: ImageReview, retry?: Retry }) {
  if (!review.cards.length) return null
  return <section className="panel result-panel" aria-label="Права на изображения">
    <div className="section-heading"><h2>Права на изображения</h2></div>
    {review.cards.map((card, index) => <ImageResult key={card.id ?? index} card={card} retry={retry} />)}
  </section>
}
