import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// GitHub Pages serves this app from https://<user>.github.io/Samvad/app/.
// Vite needs `base` set so built asset URLs (CSS/JS) resolve under that
// subpath. In dev (`npm run dev`), base stays at '/' so http://localhost:5173
// still works unmodified.
export default defineConfig(({ command }) => ({
  plugins: [react()],
  base: command === 'build' ? '/Samvad/app/' : '/',
}))
