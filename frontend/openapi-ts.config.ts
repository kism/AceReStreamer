// ponytail: plain object, no defineConfig import. openapi-ts runs via dlx with TS 6
// (TS 7 has no JS compiler API); importing it here would load it against TS 7 and crash.
export default {
  input: "./openapi.json",
  output: "./src/client",

  plugins: [
    {
      name: "@hey-api/client-fetch",
      // Legacy-client behaviour: throw on error, resolve with data directly
      throwOnError: true,
    },
    {
      name: "@hey-api/sdk",
      // NOTE: this doesn't allow tree-shaking
      asClass: true,
      classNameBuilder: "{{name}}Service",
      responseStyle: "data",
    },
  ],
}
