import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { debounce } from 'es-toolkit'
import { ArrowUpDown, Calendar, ChartPie, ChevronDown, RefreshCw, SearchIcon, User, X } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

const sortSections = [
  {
    key: 'username',
    icon: User,
    label: 'username',
    asc: 'username',
    desc: '-username',
    ascHintKey: 'sort.hints.az',
    descHintKey: 'sort.hints.za',
  },
  {
    key: 'createdAt',
    icon: Calendar,
    label: 'createdAt',
    asc: 'created_at',
    desc: '-created_at',
    ascHintKey: 'sort.hints.oldest',
    descHintKey: 'sort.hints.newest',
  },
  {
    key: 'usage',
    icon: ChartPie,
    label: 'dataUsage',
    asc: 'used_traffic',
    desc: '-used_traffic',
    ascHintKey: 'sort.hints.lowToHigh',
    descHintKey: 'sort.hints.highToLow',
  },
] as const

interface BaseFilters {
  sort?: string
  username?: string | null
  limit?: number
  offset?: number
}

interface FiltersProps<T extends BaseFilters> {
  filters: T
  onFilterChange: (filters: Partial<T>) => void
  handleSort?: (column: string, fromDropdown?: boolean) => void
  refetch?: () => Promise<unknown>
  totalItems?: number
}

export function Filters<T extends BaseFilters>({ filters, onFilterChange, handleSort, refetch }: FiltersProps<T>) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const [search, setSearch] = useState(filters.username || '')
  const onFilterChangeRef = useRef(onFilterChange)
  const compactActionButtonClass = 'relative flex h-9 w-9 items-center justify-center rounded-lg border'

  // Keep the ref in sync with the prop
  onFilterChangeRef.current = onFilterChange

  // Debounced search function
  const setSearchField = useCallback(
    debounce((value: string) => {
      onFilterChangeRef.current({
        username: value || undefined,
        offset: 0, // Reset to first page when search is updated
      } as Partial<T>)
    }, 300),
    [],
  )

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      setSearchField.cancel()
    }
  }, [setSearchField])

  // Handle input change
  const handleSearchChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    setSearch(e.target.value)
    setSearchField(e.target.value)
  }

  // Clear search field
  const clearSearch = () => {
    setSearch('')
    setSearchField.cancel()
    onFilterChangeRef.current({
      username: undefined,
      offset: 0,
    } as Partial<T>)
  }

  const getSortState = (section: (typeof sortSections)[number]) => {
    if (filters.sort === section.desc) return 'desc' as const
    if (filters.sort === section.asc) return 'asc' as const
    return 'none' as const
  }

  const handleCompactSort = (section: (typeof sortSections)[number]) => {
    if (!handleSort) return

    const state = getSortState(section)
    const nextSort = state === 'none' ? section.desc : section.asc
    handleSort(nextSort, true)
  }

  const handleRefreshClick = async () => {
    if (refetch) {
      await refetch()
    }
  }

  return (
    <div dir={dir} className="flex items-center gap-2 py-4 md:gap-4">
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

      {handleSort && (
        <div className="flex h-full flex-shrink-0 items-center gap-1">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button type="button" size="icon-md" variant="ghost" className={compactActionButtonClass} aria-label={t('sortOptions', { defaultValue: 'Sort Options' })}>
                <ArrowUpDown className="h-4 w-4" />
                {filters.sort && filters.sort !== '-created_at' && <div className="bg-primary absolute -top-1 -right-1 h-2 w-2 rounded-full" />}
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="max-h-72 w-52 overflow-y-auto">
              <DropdownMenuLabel className="text-muted-foreground px-2 py-1 text-[10px]">{t('sortOptions', { defaultValue: 'Sort Options' })}</DropdownMenuLabel>
              <DropdownMenuSeparator />
              {sortSections.map(section => {
                const state = getSortState(section)
                return (
                  <DropdownMenuItem key={section.key} onClick={() => handleCompactSort(section)} className={cn('flex items-center gap-1.5 px-2 py-1.5 text-[11px]', state !== 'none' && 'bg-accent')}>
                    <section.icon className="text-muted-foreground h-3 w-3" />
                    <span className="truncate">{t(section.label)}</span>
                    {state !== 'none' && (
                      <>
                        <span className="text-muted-foreground ml-auto text-[10px]">{t(state === 'desc' ? section.descHintKey : section.ascHintKey)}</span>
                        <ChevronDown className={cn('h-2.5 w-2.5 flex-shrink-0', state === 'asc' && 'rotate-180')} />
                      </>
                    )}
                  </DropdownMenuItem>
                )
              })}
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      )}

      {/* Refresh Button */}
      <div className="flex h-full flex-shrink-0 items-center gap-0">
        <Button type="button" size="icon-md" onClick={handleRefreshClick} variant="ghost" className={compactActionButtonClass}>
          <RefreshCw className="h-4 w-4" />
        </Button>
      </div>
    </div>
  )
}
