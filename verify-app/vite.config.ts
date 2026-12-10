import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The build lands in the FastAPI app's static folder and is served at /verify/<household>.
// `npm run dev` proxies the API to the app running on port 8000.
export default defineConfig({
  plugins: [react()],
  base: "/static/verify/",
  build: { outDir: "../app/web/static/verify", emptyOutDir: true },
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
});
