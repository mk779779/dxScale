import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
export default defineConfig({
  base: "/console/",
  plugins: [react()],
  server: {
    proxy: {
      "/v1": { target: "http://127.0.0.1:58001" },
      "/readyz": { target: "http://127.0.0.1:58001" },
    },
  },
});
