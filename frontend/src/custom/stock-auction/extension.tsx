import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'

const StockAuctionTab = lazy(() => import('./StockAuctionTab'))

const extension: FrontendExtension = {
  id: 'official.stock-auction',
  apiVersion: 1,
  slots: [
    { name: 'stock-preview.tabs', id: 'auction', label: '竞价', order: 10, component: StockAuctionTab },
    { name: 'stock-preview.side-panels', id: 'auction', label: '竞价', order: 10, component: StockAuctionTab },
  ],
}

export default extension
