import { useTranslation } from 'react-i18next'
import { BookOpen, Bot, MessageSquare, RefreshCw, Sparkles, Wrench } from 'lucide-react'
import PageHeader from '@/components/layout/page-header'
import { Button } from '@/components/ui/button'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { Skeleton } from '@/components/ui/skeleton'
import { useAdmin } from '@/hooks/use-admin'
import { hasPermission } from '@/utils/rbac'
import { useAgentInstructions, useAgentSettings, useAgentStatus, useAgentTools } from '@/features/agent/api'
import { AgentStatusOverview } from '@/features/agent/components/agent-status-overview'
import { AgentSettingsForm } from '@/features/agent/components/agent-settings-form'
import { AgentPrinciplesEditor } from '@/features/agent/components/agent-principles-editor'
import { AgentKnowledgeTab } from '@/features/agent/components/agent-knowledge-tab'
import { AgentChatTab } from '@/features/agent/components/agent-chat-tab'

function ToolsTab() {
  const { t } = useTranslation()
  const toolsQuery = useAgentTools()

  if (toolsQuery.isLoading) {
    return (
      <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
        {Array.from({ length: 6 }).map((_, index) => (
          <Skeleton key={index} className="h-20 rounded-xl" />
        ))}
      </div>
    )
  }

  const tools = toolsQuery.data ?? []

  return (
    <div className="space-y-3">
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t('agent.tools.title')}</CardTitle>
          <CardDescription className="text-xs">{t('agent.tools.description')}</CardDescription>
        </CardHeader>
        <CardContent className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
          {tools.length === 0 && <p className="text-muted-foreground text-xs">{t('agent.tools.empty')}</p>}
          {tools.map(tool => (
            <div key={tool.name} className="border-border/60 rounded-lg border p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="truncate font-mono text-xs font-semibold" dir="ltr">
                  {tool.name}
                </span>
                <div className="flex shrink-0 items-center gap-1">
                  <Badge variant="blank">{tool.min_tier}</Badge>
                  {tool.write && <Badge variant="orange">{t('agent.tools.write')}</Badge>}
                </div>
              </div>
              <p className="text-muted-foreground mt-1.5 text-[11px] leading-relaxed">{tool.description}</p>
            </div>
          ))}
        </CardContent>
      </Card>
    </div>
  )
}

export default function AgentPage() {
  const { t } = useTranslation()
  const { admin } = useAdmin()
  const canUpdate = hasPermission(admin, 'agent', 'configure')
  const canChat = hasPermission(admin, 'agent', 'chat')

  const statusQuery = useAgentStatus()
  const settingsQuery = useAgentSettings()
  const instructionsQuery = useAgentInstructions()

  const refreshAll = () => {
    void statusQuery.refetch()
    void settingsQuery.refetch()
    void instructionsQuery.refetch()
  }

  return (
    <>
      <PageHeader title="agent.title" description="agent.description" />
      <div className="flex flex-1 flex-col gap-4 px-4 pb-6">
        {!canUpdate && <div className="text-muted-foreground border-border/60 bg-muted/30 rounded-lg border px-3 py-2 text-xs">{t('agent.readOnlyNotice')}</div>}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Badge variant={statusQuery.data?.enabled ? 'green' : 'red'}>
              <Bot className="mr-1 h-3 w-3" />
              {statusQuery.data?.enabled ? t('agent.status.enabled') : t('agent.status.disabled')}
            </Badge>
            {statusQuery.data && (
              <Badge variant="blank" dir="ltr">
                {statusQuery.data.provider} · {statusQuery.data.model}
              </Badge>
            )}
          </div>
          <Button type="button" variant="outline" size="sm" onClick={refreshAll} disabled={statusQuery.isFetching}>
            <RefreshCw className={statusQuery.isFetching ? 'mr-1 h-3.5 w-3.5 animate-spin' : 'mr-1 h-3.5 w-3.5'} />
            {t('agent.refresh')}
          </Button>
        </div>

        <AgentStatusOverview status={statusQuery.data} isLoading={statusQuery.isLoading} />

        <Tabs defaultValue="settings" className="w-full">
          <TabsList className="mb-3 h-auto flex-wrap">
            <TabsTrigger value="settings" className="gap-1.5">
              <Sparkles className="h-3.5 w-3.5" />
              {t('agent.tabs.settings')}
            </TabsTrigger>
            <TabsTrigger value="principles" className="gap-1.5">
              <Sparkles className="h-3.5 w-3.5" />
              {t('agent.tabs.principles')}
            </TabsTrigger>
            <TabsTrigger value="knowledge" className="gap-1.5">
              <BookOpen className="h-3.5 w-3.5" />
              {t('agent.tabs.knowledge')}
            </TabsTrigger>
            <TabsTrigger value="chat" className="gap-1.5">
              <MessageSquare className="h-3.5 w-3.5" />
              {t('agent.tabs.chat')}
            </TabsTrigger>
            <TabsTrigger value="tools" className="gap-1.5">
              <Wrench className="h-3.5 w-3.5" />
              {t('agent.tabs.tools')}
            </TabsTrigger>
          </TabsList>

          <TabsContent value="settings">
            <AgentSettingsForm settings={settingsQuery.data} isLoading={settingsQuery.isLoading} canUpdate={canUpdate} />
          </TabsContent>
          <TabsContent value="principles">
            <AgentPrinciplesEditor instructions={instructionsQuery.data} isLoading={instructionsQuery.isLoading} canUpdate={canUpdate} />
          </TabsContent>
          <TabsContent value="knowledge">
            <AgentKnowledgeTab canUpdate={canUpdate} />
          </TabsContent>
          <TabsContent value="chat">{canChat ? <AgentChatTab canChat={canChat} /> : <p className="text-muted-foreground text-xs">{t('agent.chat.noPermission')}</p>}</TabsContent>
          <TabsContent value="tools">
            <ToolsTab />
          </TabsContent>
        </Tabs>
      </div>
    </>
  )
}
