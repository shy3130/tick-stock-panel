import type { FrontendExtension } from '@/extensions/types'
import { EqualWeightSetting } from './EqualWeightSetting'
import { SidebarIndexIntraday } from './SidebarIndexIntraday'

const extension: FrontendExtension = {
  id: 'sidebar.index-intraday',
  apiVersion: 1,
  slots: [
    {
      name: 'layout.market.extra',
      id: 'sidebar-index-intraday',
      order: 100,
      component: SidebarIndexIntraday,
    },
    {
      name: 'settings.system.section',
      id: 'sidebar-index-intraday-equal-weight',
      order: 110,
      component: EqualWeightSetting,
    },
  ],
}

export default extension
