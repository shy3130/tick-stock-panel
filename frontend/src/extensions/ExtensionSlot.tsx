import type { ComponentType, ReactNode } from 'react'
import type { FrontendSlotContextMap, FrontendSlotName } from './types'
import { getFrontendSlotRegistrations } from './registry'
import { ExtensionBoundary } from './ExtensionBoundary'

type Props<K extends FrontendSlotName> = {
  name: K
  context: FrontendSlotContextMap[K]
  compact?: boolean
  fallback?: ReactNode
}

export function ExtensionSlot<K extends FrontendSlotName>({ name, context, compact, fallback = null }: Props<K>) {
  const registrations = getFrontendSlotRegistrations(name)
  if (registrations.length === 0) return <>{fallback}</>
  return registrations.map(registration => {
    // Registrations were selected by this exact slot name; preserve the context correlation.
    const SlotComponent = registration.component as ComponentType<FrontendSlotContextMap[K]>
    return (
      <ExtensionBoundary
        key={`${registration.extensionId}:${registration.id}`}
        extensionId={registration.extensionId}
        compact={compact}
      >
        <SlotComponent {...context} />
      </ExtensionBoundary>
    )
  })
}
