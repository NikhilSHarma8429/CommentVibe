import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  // The site is served at nikhilsharma.space/commentvibe/
  base: '/commentvibe/',
  plugins: [react()],
})
