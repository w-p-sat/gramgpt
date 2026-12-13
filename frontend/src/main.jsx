import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'
import { ActionNotifications } from './ActionButton'
import { installClientHeader } from './buttonActions'

installClientHeader()

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <ActionNotifications><App /></ActionNotifications>
  </StrictMode>,
)
