import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { App } from './App'
import { ApiError, captureToken } from './lib/api'
import './styles/main.css'

captureToken()
const queryClient = new QueryClient({
  defaultOptions: { queries: {
    staleTime: 1000,
    retry: (count, error) => count < 1 && !(error instanceof ApiError && error.status >= 400 && error.status < 500),
  } },
})
createRoot(document.getElementById('app')!).render(<QueryClientProvider client={queryClient}><App /></QueryClientProvider>)
