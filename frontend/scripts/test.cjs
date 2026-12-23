const fs = require('fs');
const ts = require('typescript');
const path = require('path');
function loadTypeScript(module, filename) {
  const source = fs.readFileSync(filename, 'utf8');
  const output = ts.transpileModule(source, {
    fileName: filename,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX
    }
  }).outputText;
  module._compile(output, filename);
}
require.extensions['.ts'] = loadTypeScript;
require.extensions['.tsx'] = loadTypeScript;
for (const filename of fs.readdirSync('tests').filter(name => name.endsWith('.test.ts'))) require(path.resolve('tests', filename));
