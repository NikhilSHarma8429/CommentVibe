import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  // The site is served at nikhilsharma.space/commentvibe/. Building into dist/commentvibe/
  // lets the Cloudflare Worker (wrangler.jsonc) serve dist/ with the same paths.
  base: '/commentvibe/',
  build: {
    outDir: 'dist/commentvibe',
    emptyOutDir: true,
  },
  plugins: [react()],
})
