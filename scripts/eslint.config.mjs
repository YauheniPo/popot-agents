import js from "@eslint/js";
import globals from "globals";

export default [
  js.configs.recommended,
  {
    files: ["**/*.mjs"],
    rules: { "no-unused-vars": ["error", { ignoreRestSiblings: true }] },
    languageOptions: { globals: globals.nodeBuiltin },
  },
];
