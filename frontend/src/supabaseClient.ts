import { createClient } from '@supabase/supabase-js'

// ВСТАВЬ СВОИ ДАННЫЕ ИЗ SUPABASE
const supabaseUrl = 'https://TraceMuse.supabase.co'
const supabaseKey = 'sb_publishable_wCTr4EHJ9OhUqDTRf-SrdQ_bEj2SpeS'
// ВСТАВЬ ССЫЛКУ НА ТВОЙ API НА RENDER
export const RENDER_API_URL = 'https://TraceMuse.onrender.com/api/upload'

export const supabase = createClient(supabaseUrl, supabaseKey)