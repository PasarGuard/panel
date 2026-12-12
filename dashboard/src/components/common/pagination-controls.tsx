import { Pagination, PaginationContent, PaginationEllipsis, PaginationItem, PaginationLink, PaginationNext, PaginationPrevious } from '@/components/ui/pagination'
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { useTranslation } from 'react-i18next'
import { LoaderCircle } from 'lucide-react'

function getPaginationRange(currentPage: number, totalPages: number) {
  const delta = 2 // Number of pages to show on each side of current page
  const range: number[] = []

  // Handle small number of pages
  if (totalPages <= 5) {
    for (let i = 0; i < totalPages; i++) {
      range.push(i)
    }
    return range
  }

  // Always include first and last page
  range.push(0)

  // Calculate start and end of range
  let start = Math.max(1, currentPage - delta)
  let end = Math.min(totalPages - 2, currentPage + delta)

  // Adjust range if current page is near start or end
  if (currentPage - delta <= 1) {
    end = Math.min(totalPages - 2, start + 2 * delta)
  }
  if (currentPage + delta >= totalPages - 2) {
    start = Math.max(1, totalPages - 3 - 2 * delta)
  }

  // Add ellipsis if needed
  if (start > 1) {
    range.push(-1) // -1 represents ellipsis
  }

  // Add pages in range
  for (let i = start; i <= end; i++) {
    range.push(i)
  }

  // Add ellipsis if needed
  if (end < totalPages - 2) {
    range.push(-1) // -1 represents ellipsis
  }

  // Add last page
  if (totalPages > 1) {
    range.push(totalPages - 1)
  }

  return range
}

type PaginationControlsProps = {
  currentPage: number
  totalPages: number
  isLoading: boolean
  onPageChange: (page: number) => void
  pageSize?: { value: number; onChange: (value: number) => void }
  compact?: boolean
}

export function PaginationControls({ currentPage, totalPages, isLoading, onPageChange, pageSize, compact = false }: PaginationControlsProps) {
  const { t } = useTranslation()

  const paginationRange = getPaginationRange(currentPage, totalPages)
  const dir = useDirDetection()
  return (
    <div className="mt-4 flex flex-col-reverse items-center justify-between gap-4 md:flex-row">
      {pageSize && (
        <div className="flex items-center gap-2">
          <Select value={String(pageSize.value)} onValueChange={value => pageSize.onChange(Number(value))} disabled={isLoading}>
            <SelectTrigger className="w-[70px]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectGroup>
                {[10, 20, 30, 40, 50].map(size => (
                  <SelectItem key={size} value={String(size)}>
                    {size}
                  </SelectItem>
                ))}
              </SelectGroup>
            </SelectContent>
          </Select>
          <span className="text-muted-foreground text-sm whitespace-nowrap">{t('itemsPerPage')}</span>
        </div>
      )}

      <Pagination dir="ltr" className={cn(pageSize && 'md:justify-end', dir === 'rtl' && 'flex-row-reverse')}>
        <PaginationContent className={compact ? 'max-w-[300px] overflow-x-auto sm:max-w-full' : cn('w-full justify-center overflow-x-auto', dir === 'rtl' ? 'md:justify-start' : 'md:justify-end')}>
          <PaginationItem>
            <PaginationPrevious onClick={() => onPageChange(currentPage - 1)} disabled={currentPage === 0 || isLoading} />
          </PaginationItem>
          {paginationRange.map((pageNumber, i) =>
            pageNumber === -1 ? (
              <PaginationItem key={`ellipsis-${i}`}>
                <PaginationEllipsis />
              </PaginationItem>
            ) : (
              <PaginationItem key={pageNumber}>
                <PaginationLink
                  isActive={currentPage === pageNumber}
                  onClick={() => onPageChange(pageNumber)}
                  disabled={isLoading}
                  className={isLoading && currentPage === pageNumber ? 'opacity-70' : ''}
                >
                  {isLoading && currentPage === pageNumber ? (
                    <div className="flex items-center">
                      <LoaderCircle className="mr-1 h-3 w-3 animate-spin" />
                      {pageNumber + 1}
                    </div>
                  ) : (
                    pageNumber + 1
                  )}
                </PaginationLink>
              </PaginationItem>
            ),
          )}
          <PaginationItem>
            <PaginationNext onClick={() => onPageChange(currentPage + 1)} disabled={currentPage === totalPages - 1 || totalPages === 0 || isLoading} />
          </PaginationItem>
        </PaginationContent>
      </Pagination>
    </div>
  )
}
