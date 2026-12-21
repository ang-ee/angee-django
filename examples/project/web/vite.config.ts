import { fileURLToPath } from "node:url";
import { defineAngeeWebViteConfig } from "@angee/app/vite";

export default defineAngeeWebViteConfig({
  prebundleAngeePackages: true,
  gqlRuntimeDir: fileURLToPath(new URL("../runtime/gql/", import.meta.url)),
});
