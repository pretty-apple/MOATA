import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import Share from './pages/Share.tsx'
import './index.css'

window.addEventListener('hashchange', () => window.location.reload())

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Share token={window.location.hash.slice(1)} />
  </StrictMode>,
)
