import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { BrainCircuit } from 'lucide-react'

export const KronosPage = lazy(() => import('./Page').then(m => ({ default: m.KronosPage })))

const extension: FrontendExtension = {
  id: 'official.kronos',
  apiVersion: 1,
  routes: [
    { id: 'kronos', path: '/kronos', component: KronosPage },
  ],
  navigation: [
    { id: 'kronos', routeId: 'kronos', label: 'Kronos 预测', icon: BrainCircuit, order: 60 },
  ],
}

export default extension
