import { existsSync } from 'node:fs'
import { createServer } from 'vite'

const marker = process.argv[2]
const server = await createServer({
  server: { host: '127.0.0.1', port: 5173, strictPort: true },
})
const timer = setInterval(() => {
  if (existsSync(marker)) void close()
}, 250)

async function close() {
  clearInterval(timer)
  process.removeListener('SIGINT', close)
  process.removeListener('SIGTERM', close)
  await server.close()
}

process.once('SIGINT', close)
process.once('SIGTERM', close)
try {
  await server.listen()
} catch (error) {
  await close()
  throw error
}
