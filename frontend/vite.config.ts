import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    port: 7462,
    // Fail loudly when 7462 is taken instead of silently moving to another port.
    strictPort: true,
  },
  preview: {
    port: 7462,
    strictPort: true,
  },
})
