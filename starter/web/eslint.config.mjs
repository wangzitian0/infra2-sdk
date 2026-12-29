import js from "@eslint/js";
import next from "@next/eslint-plugin-next";
import { defineConfig, globalIgnores } from "eslint/config";
import hooks from "eslint-plugin-react-hooks";
import ts from "typescript-eslint";

export default defineConfig([
  globalIgnores([".next/", "next-env.d.ts", "src/lib/api/schema.ts"]),
  js.configs.recommended,
  ts.configs.recommended,
  hooks.configs.flat.recommended,
  next.configs["core-web-vitals"],
]);
