import { z } from 'zod'

export const groupFormSchema = z
  .object({
    name: z.string().min(1, 'Name is required'),
    // Whole inbounds: every host of the inbound, including hosts added later.
    inbound_tags: z.array(z.string()),
    // Individual hosts: only these hosts.
    host_ids: z.array(z.number()),
    is_disabled: z.boolean().optional(),
  })
  .refine(values => values.inbound_tags.length > 0 || values.host_ids.length > 0, {
    // Translation key; FormMessage translates it.
    message: 'group.selectHostOrInbound',
    path: ['host_ids'],
  })

export type GroupFormValues = z.infer<typeof groupFormSchema>

export const groupFormDefaultValues: Partial<GroupFormValues> = {
  name: '',
  inbound_tags: [],
  host_ids: [],
  is_disabled: false,
}
