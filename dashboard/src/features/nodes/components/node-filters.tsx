import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { useDebouncedSearch } from '@/hooks/use-debounced-search'
import { SearchIcon, X, RefreshCw, Filter } from 'lucide-react'
import { useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import { RefetchOptions } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { NodeStatus } from '@/service/api'
import ViewToggle, { ViewMode } from '@/components/common/view-toggle'

interface NodeFiltersProps {
  filters: {
    search?: string
    limit: number
    offset: number
    status?: NodeStatus[]
    core_id?: number
  }
  onFilterChange: (filters: Partial<NodeFiltersProps['filters']>) => void
  refetch?: (options?: RefetchOptions) => Promise<unknown>
  isFetching?: boolean
  advanceSearchOnOpen: (status: boolean) => void
  onClearAdvanceSearch?: () => void
  viewMode?: ViewMode
  onViewModeChange?: (mode: ViewMode) => void
}

export const NodeFilters = ({ filters, onFilterChange, refetch, isFetching, advanceSearchOnOpen, onClearAdvanceSearch, viewMode, onViewModeChange }: NodeFiltersProps) => {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { search, debouncedSearch, setSearch } = useDebouncedSearch(filters.search || '', 300)

  // Update filters when debounced search changes
  useEffect(() => {
    onFilterChange({
      search: debouncedSearch || undefined,
      offset: 0,
    })
  }, [debouncedSearch, onFilterChange])

  const handleSearchChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    setSearch(e.target.value)
  }

  const clearSearch = () => {
    setSearch('')
    onFilterChange({
      search: undefined,
      offset: 0,
    })
  }

  const handleManualRefresh = () => {
    if (refetch) {
      refetch()
    }
  }

  const handleOpenAdvanceSearch = () => {
    advanceSearchOnOpen(true)
  }

  // Check if any advance search filters are active
  const hasActiveAdvanceFilters = () => {
    const status = filters.status
    const core_id = filters.core_id
    return (status && status.length > 0) || core_id !== undefined
  }

  // Get the count of active advance filters
  const getActiveFiltersCount = () => {
    const status = filters.status
    const core_id = filters.core_id
    let count = 0
    if (status && status.length > 0) count++
    if (core_id !== undefined) count++
    return count
  }

  return (
    <div dir={dir} className="flex items-center gap-2 md:gap-4">
      {/* Search Input */}
      <div className="relative min-w-0 flex-1 md:w-[calc(100%/3-10px)] md:flex-none">
        <SearchIcon className={cn('absolute', dir === 'rtl' ? 'right-2' : 'left-2', 'text-muted-foreground top-1/2 h-4 w-4 -translate-y-1/2')} />
        <Input placeholder={t('search')} value={search} onChange={handleSearchChange} className="pr-10 pl-8" />
        {search && (
          <button type="button" onClick={clearSearch} className={cn('absolute', dir === 'rtl' ? 'left-2' : 'right-2', 'text-muted-foreground hover:text-foreground top-1/2 -translate-y-1/2')}>
            <X className="h-4 w-4" />
          </button>
        )}
      </div>

      <div className="flex flex-shrink-0 items-center gap-2">
        {/* Advanced Filter Button */}
        <div className="flex h-full flex-shrink-0 items-center gap-1">
          <Button type="button" size="icon-md" variant="ghost" className="relative flex h-9 w-9 items-center justify-center rounded-lg border" onClick={handleOpenAdvanceSearch}>
            <Filter className="h-4 w-4" />
            {hasActiveAdvanceFilters() && (
              <Badge variant="default" className="bg-primary text-primary-foreground absolute -top-1 -right-1 flex h-4 w-4 items-center justify-center rounded-full p-0 text-[10.5px]">
                {getActiveFiltersCount()}
              </Badge>
            )}
          </Button>
          {hasActiveAdvanceFilters() && onClearAdvanceSearch && (
            <Popover>
              <PopoverTrigger asChild>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className={cn('h-9 w-9 p-0', dir === 'rtl' ? 'rounded-r-none border-r-0' : 'rounded-l-none border-l-0')}
                  onClick={onClearAdvanceSearch}
                >
                  <X className="h-3 w-3" />
                </Button>
              </PopoverTrigger>
              <PopoverContent className="w-auto p-2" side={dir === 'rtl' ? 'left' : 'right'} align="center">
                <p className="text-sm">{t('clearAllFilters', { defaultValue: 'Clear All Filters' })}</p>
              </PopoverContent>
            </Popover>
          )}
        </div>

        {/* Refresh Button */}
        <Button
          type="button"
          size="icon-md"
          onClick={handleManualRefresh}
          variant="ghost"
          className={cn('relative flex h-9 w-9 items-center justify-center rounded-lg border transition-all duration-200', isFetching && 'opacity-70')}
          aria-label={t('autoRefresh.refreshNow')}
          title={t('autoRefresh.refreshNow')}
        >
          <RefreshCw className={cn('h-4 w-4', isFetching && 'animate-spin')} />
        </Button>
        {viewMode && onViewModeChange && <ViewToggle value={viewMode} onChange={onViewModeChange} />}
      </div>
    </div>
  )
}
