import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Bot, Check, Loader2, Send, Sparkles, User, X } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'
import { useAgentChat, type AgentChatResponse } from '../api'

interface ChatTurn {
  id: string
  role: 'user' | 'assistant'
  text: string
  meta?: AgentChatResponse
  error?: boolean
}

const newSessionKey = () => (globalThis.crypto?.randomUUID ? `dash-${globalThis.crypto.randomUUID()}` : `dash-${Date.now()}`)

export function AgentChatTab({ canChat }: { canChat: boolean }) {
  const { t, i18n } = useTranslation()
  const chatMutation = useAgentChat()
  const [sessionKey, setSessionKey] = useState<string>(newSessionKey)
  const [input, setInput] = useState('')
  const [turns, setTurns] = useState<ChatTurn[]>([])
  const listRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: 'smooth' })
  }, [turns.length, chatMutation.isPending])

  const send = (text: string, confirmActionId?: number) => {
    const value = text.trim()
    if (!value || chatMutation.isPending) return

    const display = confirmActionId ? t('agent.chat.confirmSent', { id: confirmActionId }) : value
    setTurns(current => [...current, { id: `u-${Date.now()}`, role: 'user', text: display }])
    setInput('')

    chatMutation.mutate(
      { text: value, session_key: sessionKey, locale: i18n.language, confirm_action_id: confirmActionId ?? null },
      {
        onSuccess: data => {
          setSessionKey(data.session_key)
          setTurns(current => [...current, { id: `a-${Date.now()}`, role: 'assistant', text: data.reply, meta: data }])
        },
        onError: error => {
          setTurns(current => [...current, { id: `e-${Date.now()}`, role: 'assistant', text: (error as Error)?.message || t('agent.chat.failed'), error: true }])
        },
      },
    )
  }

  return (
    <Card className="flex min-h-[560px] flex-col">
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-2 text-base">
              <Sparkles className="text-primary h-4 w-4" />
              {t('agent.chat.title')}
            </CardTitle>
            <CardDescription className="text-xs">{t('agent.chat.description')}</CardDescription>
          </div>
          <div className="flex items-center gap-2">
            <Badge variant="blank" dir="ltr" className="max-w-[220px] truncate">
              {sessionKey}
            </Badge>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => {
                setSessionKey(newSessionKey())
                setTurns([])
              }}
            >
              {t('agent.chat.newChat')}
            </Button>
          </div>
        </div>
      </CardHeader>

      <CardContent className="flex min-h-0 flex-1 flex-col gap-3">
        <div ref={listRef} className="dashboard-scroll max-h-[420px] min-h-[260px] flex-1 space-y-3 overflow-y-auto pe-1">
          {turns.length === 0 && (
            <div className="text-muted-foreground flex h-full flex-col items-center justify-center gap-2 text-center text-xs">
              <Bot className="h-8 w-8 opacity-40" />
              <p>{t('agent.chat.empty')}</p>
            </div>
          )}
          {turns.map(turn => (
            <div key={turn.id} className={cn('flex gap-2', turn.role === 'user' ? 'justify-end' : 'justify-start')}>
              {turn.role === 'assistant' && (
                <span className="bg-primary/10 text-primary mt-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-full">
                  <Bot className="h-4 w-4" />
                </span>
              )}
              <div className={cn('max-w-[85%] space-y-2', turn.role === 'user' && 'items-end')}>
                <div
                  className={cn(
                    'rounded-xl px-3 py-2 text-xs leading-relaxed whitespace-pre-wrap',
                    turn.role === 'user' ? 'bg-primary text-primary-foreground' : turn.error ? 'bg-red-500/10 text-red-600 dark:text-red-400' : 'bg-muted/60',
                  )}
                  dir="auto"
                >
                  {turn.text}
                </div>

                {turn.meta && (turn.meta.intent !== 'answer' || turn.meta.provider) && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge variant="blank" dir="ltr">
                      {turn.meta.intent}
                    </Badge>
                    <Badge variant="blue" dir="ltr">
                      {turn.meta.provider}
                    </Badge>
                  </div>
                )}

                {turn.meta?.citations && turn.meta.citations.length > 0 && (
                  <div className="space-y-1">
                    <p className="text-muted-foreground text-[10px]">{t('agent.chat.citations')}</p>
                    {turn.meta.citations.map(citation => (
                      <div key={`${citation.doc_key}-${citation.score}`} className="bg-muted/30 border-border/40 rounded-md border px-2 py-1">
                        <p className="truncate text-[11px] font-medium">{citation.title}</p>
                        <p className="text-muted-foreground line-clamp-2 text-[10px]">{citation.snippet}</p>
                      </div>
                    ))}
                  </div>
                )}

                {turn.meta?.executed && turn.meta.executed.length > 0 && (
                  <div className="space-y-1">
                    {turn.meta.executed.map(action => (
                      <div key={action.id} className="flex items-center gap-1.5 rounded-md border border-green-300/60 bg-green-500/5 px-2 py-1 text-[11px] text-green-700 dark:text-green-400">
                        <Check className="h-3 w-3" />
                        <span className="truncate">{action.summary}</span>
                        <Badge variant="green">{action.status}</Badge>
                      </div>
                    ))}
                  </div>
                )}

                {turn.meta?.pending_action && (
                  <div className="rounded-lg border border-amber-300/70 bg-amber-500/5 p-2.5">
                    <p className="text-[11px] font-medium text-amber-700 dark:text-amber-400">{t('agent.chat.pendingTitle')}</p>
                    <p className="mt-0.5 text-xs">{turn.meta.pending_action.summary}</p>
                    <p className="text-muted-foreground mt-0.5 font-mono text-[10px]" dir="ltr">
                      {turn.meta.pending_action.tool} · #{turn.meta.pending_action.id}
                    </p>
                    <div className="mt-2 flex gap-2">
                      <Button type="button" size="sm" onClick={() => send(t('agent.chat.confirmText'), turn.meta?.pending_action?.id)} disabled={!canChat || chatMutation.isPending}>
                        <Check className="mr-1 h-3.5 w-3.5" />
                        {t('agent.chat.confirm')}
                      </Button>
                      <Button type="button" size="sm" variant="outline" onClick={() => send(t('agent.chat.rejectText'))} disabled={!canChat || chatMutation.isPending}>
                        <X className="mr-1 h-3.5 w-3.5" />
                        {t('agent.chat.reject')}
                      </Button>
                    </div>
                  </div>
                )}

                {turn.meta?.suggestions && turn.meta.suggestions.length > 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    {turn.meta.suggestions.map(suggestion => (
                      <button
                        key={suggestion}
                        type="button"
                        onClick={() => send(suggestion)}
                        disabled={!canChat || chatMutation.isPending}
                        className="hover:bg-muted border-border/60 rounded-full border px-2.5 py-1 text-[11px] transition-colors disabled:opacity-50"
                      >
                        {suggestion}
                      </button>
                    ))}
                  </div>
                )}
              </div>
              {turn.role === 'user' && (
                <span className="bg-muted mt-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-full">
                  <User className="h-4 w-4" />
                </span>
              )}
            </div>
          ))}
          {chatMutation.isPending && (
            <div className="flex items-center gap-2">
              <span className="bg-primary/10 text-primary flex h-7 w-7 items-center justify-center rounded-full">
                <Bot className="h-4 w-4" />
              </span>
              <span className="bg-muted/60 flex items-center gap-1.5 rounded-xl px-3 py-2 text-xs">
                <Loader2 className="h-3 w-3 animate-spin" />
                {t('agent.chat.thinking')}
              </span>
            </div>
          )}
        </div>

        <div className="space-y-2">
          <Textarea
            value={input}
            onChange={event => setInput(event.target.value)}
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault()
                send(input)
              }
            }}
            placeholder={t('agent.chat.placeholder')}
            rows={3}
            dir="auto"
            disabled={!canChat}
            className="resize-none text-xs"
          />
          <div className="flex items-center justify-between gap-2">
            <p className="text-muted-foreground text-[11px]">{t('agent.chat.hint')}</p>
            <Button type="button" size="sm" onClick={() => send(input)} disabled={!canChat || !input.trim() || chatMutation.isPending}>
              {chatMutation.isPending ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Send className="mr-1 h-3.5 w-3.5" />}
              {t('agent.chat.send')}
            </Button>
          </div>
        </div>
      </CardContent>
    </Card>
  )
}
