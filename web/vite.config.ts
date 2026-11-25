import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the page calls /api/* and Vite forwards it to the API on :8000 (no CORS needed).
// In docker compose, nginx does the same forwarding (web/nginx.conf).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      "/api": {
        target: process.env.API_URL ?? "http://localhost:8000",
        rewrite: (path) => path.replace(/^\/api/, ""),
      },
    },
  },
  test: { environment: "jsdom", globals: true },
});
