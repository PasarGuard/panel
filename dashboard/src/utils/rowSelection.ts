/** Selected rows keyed by row id, the shape of TanStack Table's `RowSelectionState`. */
export type RowSelection = Record<string, boolean>

export const getSelectedRowIds = (selection: RowSelection): number[] =>
  Object.entries(selection)
    .filter(([, selected]) => selected)
    .map(([rowId]) => Number(rowId))

/**
 * Selected rows after the page on screen was loaded again. Rows from other pages stay, rows of this page get their new
 * data, and `shownBefore` rows that left the page are dropped. Returns the same object when nothing changes.
 */
export const refreshSelectedRows = <T extends { id: number }>(selected: Record<number, T>, rows: T[], shownBefore: number[]): Record<number, T> => {
  const shown = new Map(rows.map(row => [row.id, row]))
  const next: Record<number, T> = {}
  let changed = false
  for (const row of Object.values(selected)) {
    const current = shown.get(row.id)
    if (current !== row) changed ||= current !== undefined || shownBefore.includes(row.id)
    if (current || !shownBefore.includes(row.id)) next[row.id] = current ?? row
  }
  return changed ? next : selected
}
