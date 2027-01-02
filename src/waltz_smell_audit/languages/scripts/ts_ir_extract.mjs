/**
 * Single-invocation TypeScript Compiler API IR extractor for waltz-smell-audit.
 *
 * Reads one JSON payload from stdin:
 *   {"repoRoot": "<abs>", "searchDirs": ["<abs>", ...], "files": ["rel/a.ts", ...]}
 *
 * Writes one JSON object to stdout:
 *   {"files": {"rel/a.ts": {"directives": [...], "functions": [...], "imports": [...]}}, "syntax_errors": [...]}
 *
 * Supports both classic TypeScript (<= 6.x JS compiler API) and TypeScript 7.x
 * (typescript-go native RPC API via typescript/unstable/sync + typescript/unstable/ast).
 * Strictly read-only: performs zero writes to repoRoot.
 */

import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const DIRECTIVE_VALUES = new Set(["use client", "use server"]);
const DECLARATION_SUFFIXES = [".d.ts", ".d.mts", ".d.cts"];

function readStdin() {
  return fs.readFileSync(0, "utf8");
}

function safeRealpath(targetPath) {
  try {
    return fs.realpathSync(targetPath);
  } catch {
    return path.resolve(targetPath);
  }
}

function isDeclarationPath(filePath) {
  const lower = String(filePath || "").toLowerCase();
  return DECLARATION_SUFFIXES.some((suffix) => lower.endsWith(suffix));
}

function toInternalRelPath(resolvedFileName, repoRootResolved, repoRootReal) {
  if (!resolvedFileName) return null;
  const absTarget = path.resolve(resolvedFileName);
  const realTarget = safeRealpath(absTarget);
  for (const [base, target] of [
    [repoRootReal, realTarget],
    [repoRootResolved, absTarget],
  ]) {
    const rel = path.relative(base, target);
    if (rel && !rel.startsWith("..") && !path.isAbsolute(rel)) {
      const posix = rel.split(path.sep).join("/");
      if (!posix.split("/").includes("node_modules")) {
        return posix;
      }
    }
  }
  return null;
}

function normalizeExternalPkg(specifier) {
  if (
    !specifier ||
    specifier === "." ||
    specifier === ".." ||
    specifier.startsWith("./") ||
    specifier.startsWith("../") ||
    specifier.startsWith("/")
  ) {
    return null;
  }
  return specifier.startsWith("node:") ? specifier.slice(5) : specifier;
}

function splitLines(text) {
  const lines = [];
  const lineStarts = [0];
  let start = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text.charCodeAt(i);
    if (ch === 10) {
      lines.push(text.slice(start, i));
      start = i + 1;
      lineStarts.push(start);
    } else if (ch === 13) {
      lines.push(text.slice(start, i));
      if (i + 1 < text.length && text.charCodeAt(i + 1) === 10) {
        i += 1;
      }
      start = i + 1;
      lineStarts.push(start);
    }
  }
  if (start < text.length) {
    lines.push(text.slice(start));
  }
  return { lines, lineStarts };
}

function offsetToLine(lineStarts, offset) {
  let lo = 0;
  let hi = lineStarts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (lineStarts[mid] <= offset) {
      lo = mid;
    } else {
      hi = mid - 1;
    }
  }
  return lo + 1;
}

function getNodeStart(node, sf, text) {
  if (typeof node.getStart === "function") {
    return node.getStart(sf);
  }
  let pos = typeof node.pos === "number" ? node.pos : 0;
  while (pos < text.length) {
    const ch = text[pos];
    if (ch === " " || ch === "\t" || ch === "\r" || ch === "\n") {
      pos += 1;
      continue;
    }
    if (ch === "/" && text[pos + 1] === "/") {
      pos += 2;
      while (pos < text.length && text[pos] !== "\n" && text[pos] !== "\r") {
        pos += 1;
      }
      continue;
    }
    if (ch === "/" && text[pos + 1] === "*") {
      pos += 2;
      while (pos + 1 < text.length && !(text[pos] === "*" && text[pos + 1] === "/")) {
        pos += 1;
      }
      pos = Math.min(text.length, pos + 2);
      continue;
    }
    break;
  }
  return pos;
}

function getNodeEnd(node) {
  return typeof node.getEnd === "function" ? node.getEnd() : (node.end ?? 0);
}

function getNameText(nameNode) {
  if (!nameNode) return "";
  if (typeof nameNode.text === "string") return nameNode.text;
  if (typeof nameNode.escapedText === "string") return String(nameNode.escapedText);
  return "";
}

function formatDiagMessage(diag, ts) {
  if (!diag) return "syntax error";
  if (ts && typeof ts.flattenDiagnosticMessageText === "function" && diag.messageText != null) {
    return ts.flattenDiagnosticMessageText(diag.messageText, " ");
  }
  if (typeof diag.text === "string") return diag.text;
  if (typeof diag.message === "string") return diag.message;
  if (typeof diag.messageText === "string") return diag.messageText;
  if (diag.messageText && typeof diag.messageText.messageText === "string") {
    return diag.messageText.messageText;
  }
  return "syntax error";
}

function resolveTypeScript(repoRootResolved, searchDirs) {
  const dirs = [];
  const seen = new Set();
  for (const rawDir of [repoRootResolved, ...(Array.isArray(searchDirs) ? searchDirs : [])]) {
    if (!rawDir) continue;
    const resolved = path.resolve(rawDir);
    if (!seen.has(resolved)) {
      seen.add(resolved);
      dirs.push(resolved);
    }
  }

  for (const dir of dirs) {
    const req = createRequire(path.join(dir, "__waltz_resolver__.cjs"));
    try {
      const tsPath = req.resolve("typescript");
      const tsMod = req(tsPath);
      return { req, tsMod, tsPath };
    } catch {
      // Try next search directory.
    }
  }
  return null;
}

function extractDirectives(sf, SK) {
  const directives = [];
  const seen = new Set();
  for (const stmt of sf.statements || []) {
    if (stmt.kind !== SK.ExpressionStatement) {
      break;
    }
    const expr = stmt.expression;
    if (!expr || expr.kind !== SK.StringLiteral) {
      break;
    }
    const val = expr.text;
    if (DIRECTIVE_VALUES.has(val) && !seen.has(val)) {
      seen.add(val);
      directives.push(val);
    }
  }
  return directives;
}

function unwrapFunctionValue(node, SK) {
  let cur = node;
  while (cur) {
    if (cur.kind === SK.ArrowFunction || cur.kind === SK.FunctionExpression) {
      return cur;
    }
    if (
      cur.kind === SK.ParenthesizedExpression ||
      cur.kind === SK.AsExpression ||
      cur.kind === SK.SatisfiesExpression ||
      cur.kind === SK.TypeAssertionExpression
    ) {
      cur = cur.expression;
    } else {
      return null;
    }
  }
  return null;
}

function makeMetric(symbolName, node, sf, text, lines, lineStarts) {
  const startPos = getNodeStart(node, sf, text);
  const endPos = getNodeEnd(node);
  const lineno = offsetToLine(lineStarts, startPos);
  const endLineno = offsetToLine(lineStarts, endPos > startPos ? endPos - 1 : startPos);
  const quote = lineno > 0 && lineno <= lines.length ? lines[lineno - 1].trim() : "";
  return {
    symbol_name: symbolName,
    loc: Math.max(1, endLineno - lineno + 1),
    lineno,
    quote,
  };
}

function extractFunctions(sf, SK, text, lines, lineStarts) {
  const metrics = [];
  for (const stmt of sf.statements || []) {
    if (stmt.kind === SK.FunctionDeclaration) {
      if (!stmt.body) continue;
      const name = getNameText(stmt.name) || "default";
      metrics.push(makeMetric(name, stmt, sf, text, lines, lineStarts));
    } else if (stmt.kind === SK.VariableStatement) {
      const decls = stmt.declarationList?.declarations || [];
      for (const decl of decls) {
        if (!decl.name || decl.name.kind !== SK.Identifier) continue;
        if (unwrapFunctionValue(decl.initializer, SK) === null) continue;
        const name = getNameText(decl.name);
        if (name) {
          metrics.push(makeMetric(name, decl, sf, text, lines, lineStarts));
        }
      }
    } else if (stmt.kind === SK.ClassDeclaration) {
      const clsName = getNameText(stmt.name);
      for (const member of stmt.members || []) {
        if (member.kind !== SK.MethodDeclaration || !member.body) continue;
        const methName = getNameText(member.name);
        if (methName) {
          const sym = clsName ? `${clsName}.${methName}` : methName;
          metrics.push(makeMetric(sym, member, sf, text, lines, lineStarts));
        }
      }
    } else if (stmt.kind === SK.ExportAssignment) {
      if (!stmt.isExportEquals && unwrapFunctionValue(stmt.expression, SK) !== null) {
        metrics.push(makeMetric("default", stmt, sf, text, lines, lineStarts));
      }
    }
  }
  return metrics;
}

function isImportTypeOnly(stmt, SK) {
  const clause = stmt.importClause;
  if (!clause) {
    // Side-effect imports (e.g. `import 'server-only'`) are never type-only.
    return false;
  }
  if (clause.isTypeOnly === true) {
    return true;
  }
  if (SK.TypeKeyword !== undefined && clause.phaseModifier === SK.TypeKeyword) {
    return true;
  }
  if (clause.name) {
    return false;
  }
  const bindings = clause.namedBindings;
  if (!bindings || bindings.kind !== SK.NamedImports) {
    return false;
  }
  const elements = bindings.elements || [];
  return elements.length > 0 && elements.every((el) => el.isTypeOnly === true);
}

function isExportTypeOnly(stmt, SK) {
  if (stmt.isTypeOnly === true) {
    return true;
  }
  const clause = stmt.exportClause;
  if (!clause || clause.kind !== SK.NamedExports) {
    return false;
  }
  const elements = clause.elements || [];
  return elements.length > 0 && elements.every((el) => el.isTypeOnly === true);
}

function collectStaticImportSpecs(sf, SK, text, lines, lineStarts) {
  const entries = [];
  for (const stmt of sf.statements || []) {
    let isTypeOnly = false;
    if (stmt.kind === SK.ImportDeclaration) {
      isTypeOnly = isImportTypeOnly(stmt, SK);
    } else if (stmt.kind === SK.ExportDeclaration) {
      if (!stmt.moduleSpecifier) continue;
      isTypeOnly = isExportTypeOnly(stmt, SK);
    } else {
      continue;
    }

    const specNode = stmt.moduleSpecifier;
    if (!specNode || specNode.kind !== SK.StringLiteral) continue;
    const specifier = specNode.text;
    if (!specifier) continue;
    const startPos = getNodeStart(stmt, sf, text);
    const lineno = offsetToLine(lineStarts, startPos);
    const quote = lineno > 0 && lineno <= lines.length ? lines[lineno - 1].trim() : "";
    entries.push({ specNode, specifier, isTypeOnly, lineno, quote });
  }
  return entries;
}

function buildImportRef(entry, internalRel) {
  if (internalRel !== null) {
    return {
      target_internal_unit: internalRel,
      external_pkg: null,
      is_type_only: entry.isTypeOnly,
      lineno: entry.lineno,
      quote: entry.quote,
    };
  }
  const externalPkg = normalizeExternalPkg(entry.specifier);
  if (externalPkg !== null) {
    return {
      target_internal_unit: null,
      external_pkg: externalPkg,
      is_type_only: entry.isTypeOnly,
      lineno: entry.lineno,
      quote: entry.quote,
    };
  }
  return null;
}

function defaultCompilerOptions(ts) {
  return {
    target: ts.ScriptTarget?.ESNext ?? 99,
    module: ts.ModuleKind?.ESNext ?? 99,
    moduleResolution:
      ts.ModuleResolutionKind?.Bundler ??
      ts.ModuleResolutionKind?.NodeNext ??
      ts.ModuleResolutionKind?.Node16 ??
      ts.ModuleResolutionKind?.NodeJs ??
      2,
    allowJs: true,
    jsx: ts.JsxEmit?.Preserve ?? 1,
    esModuleInterop: true,
    resolveJsonModule: true,
  };
}

function scriptKindForPath(ts, filePath) {
  const ext = path.extname(filePath).toLowerCase();
  if (ext === ".tsx") return ts.ScriptKind?.TSX ?? 4;
  if (ext === ".jsx") return ts.ScriptKind?.JSX ?? 2;
  if (ext === ".js" || ext === ".mjs" || ext === ".cjs") return ts.ScriptKind?.JS ?? 1;
  return ts.ScriptKind?.TS ?? 3;
}

function extractClassic(ts, repoRootResolved, repoRootReal, relFiles) {
  const SK = ts.SyntaxKind;
  const dirConfigCache = new Map();
  const configCache = new Map();
  const filesOut = {};
  const syntaxErrors = [];

  function getConfigForDir(dir) {
    if (!dirConfigCache.has(dir)) {
      const found =
        typeof ts.findConfigFile === "function" && ts.sys && typeof ts.sys.fileExists === "function"
          ? ts.findConfigFile(dir, ts.sys.fileExists, "tsconfig.json") || null
          : null;
      dirConfigCache.set(dir, found);
    }
    const configPath = dirConfigCache.get(dir);
    const cacheKey = configPath || "__default__";
    if (!configCache.has(cacheKey)) {
      let compilerOptions = defaultCompilerOptions(ts);
      if (
        configPath &&
        typeof ts.readConfigFile === "function" &&
        typeof ts.parseJsonConfigFileContent === "function"
      ) {
        const readResult = ts.readConfigFile(configPath, ts.sys.readFile);
        if (!readResult.error && readResult.config) {
          const parsed = ts.parseJsonConfigFileContent(
            readResult.config,
            ts.sys,
            path.dirname(configPath),
            undefined,
            configPath,
          );
          const definedOptions = Object.fromEntries(
            Object.entries(parsed.options || {}).filter(([, val]) => val !== undefined),
          );
          compilerOptions = {
            ...defaultCompilerOptions(ts),
            ...definedOptions,
            allowJs: true,
          };
        }
      }
      const resolutionCache =
        typeof ts.createModuleResolutionCache === "function"
          ? ts.createModuleResolutionCache(repoRootResolved, (s) => s, compilerOptions)
          : undefined;
      configCache.set(cacheKey, { compilerOptions, resolutionCache });
    }
    return configCache.get(cacheKey);
  }

  for (const relPath of relFiles) {
    const absPath = path.resolve(repoRootResolved, relPath);
    const text = fs.readFileSync(absPath, "utf8");
    const { lines, lineStarts } = splitLines(text);
    const scriptKind = scriptKindForPath(ts, absPath);
    const sf = ts.createSourceFile(
      absPath,
      text,
      ts.ScriptTarget?.Latest ?? 99,
      true,
      scriptKind,
    );

    const diags = Array.isArray(sf.parseDiagnostics) ? sf.parseDiagnostics : [];
    if (diags.length > 0) {
      const first = diags[0];
      const pos = typeof first.start === "number" ? first.start : (first.pos ?? 0);
      const line = offsetToLine(lineStarts, pos);
      const detail = formatDiagMessage(first, ts);
      syntaxErrors.push({
        rel_path: relPath,
        message: `TypeScript/JavaScript syntax error prevents AST analysis (near L${line}): ${detail}`,
      });
      continue;
    }

    const { compilerOptions, resolutionCache } = getConfigForDir(path.dirname(absPath));
    const specs = collectStaticImportSpecs(sf, SK, text, lines, lineStarts);
    const imports = [];
    for (const entry of specs) {
      let internalRel = null;
      if (typeof ts.resolveModuleName === "function") {
        const res = ts.resolveModuleName(
          entry.specifier,
          absPath,
          compilerOptions,
          ts.sys,
          resolutionCache,
        );
        const rm = res && res.resolvedModule;
        if (
          rm &&
          rm.resolvedFileName &&
          !isDeclarationPath(rm.resolvedFileName) &&
          !isDeclarationPath(rm.extension || "")
        ) {
          internalRel = toInternalRelPath(rm.resolvedFileName, repoRootResolved, repoRootReal);
        }
      }
      const ref = buildImportRef(entry, internalRel);
      if (ref !== null) {
        imports.push(ref);
      }
    }

    filesOut[relPath] = {
      directives: extractDirectives(sf, SK),
      functions: extractFunctions(sf, SK, text, lines, lineStarts),
      imports,
    };
  }

  return { files: filesOut, syntax_errors: syntaxErrors };
}

function getOwnerSourceFile(decl, SK) {
  if (!decl) return null;
  if (decl.kind === SK.SourceFile) return decl;
  if (typeof decl.getSourceFile === "function") {
    const sf = decl.getSourceFile();
    if (sf) return sf;
  }
  let cur = decl;
  while (cur && cur.parent) {
    cur = cur.parent;
    if (cur.kind === SK.SourceFile) return cur;
  }
  return cur && typeof cur.fileName === "string" ? cur : null;
}

function resolveInternalFromSymbol(symbol, SK, repoRootResolved, repoRootReal) {
  if (!symbol) return null;
  const decls = Array.isArray(symbol.declarations)
    ? symbol.declarations
    : symbol.valueDeclaration
      ? [symbol.valueDeclaration]
      : [];
  for (const decl of decls) {
    if (!decl) continue;
    if (SK.ModuleDeclaration !== undefined && decl.kind === SK.ModuleDeclaration) {
      continue;
    }
    const declSf = getOwnerSourceFile(decl, SK);
    if (!declSf || declSf.isDeclarationFile === true) {
      continue;
    }
    const fileName = declSf.fileName || declSf.path || "";
    if (!fileName || isDeclarationPath(fileName)) {
      continue;
    }
    const rel = toInternalRelPath(fileName, repoRootResolved, repoRootReal);
    if (rel !== null) {
      return rel;
    }
  }
  return null;
}

function extractTs7(req, repoRootResolved, repoRootReal, relFiles) {
  const sync = req("typescript/unstable/sync");
  const ast = req("typescript/unstable/ast");
  const SK = ast.SyntaxKind;
  const absFiles = relFiles.map((rel) => path.resolve(repoRootReal, rel));
  const filesOut = {};
  const syntaxErrors = [];

  const api = new sync.API({ cwd: repoRootReal });
  try {
    const snap = api.updateSnapshot({ openFiles: absFiles });
    for (let i = 0; i < relFiles.length; i += 1) {
      const relPath = relFiles[i];
      const absPath = absFiles[i];
      const proj = snap.getDefaultProjectForFile(absPath);
      if (!proj || !proj.program) {
        throw new Error(`No TypeScript project found for ${relPath}`);
      }
      const sf = proj.program.getSourceFile(absPath);
      if (!sf) {
        throw new Error(`SourceFile not loaded by TypeScript 7 project for ${relPath}`);
      }
      const text = typeof sf.text === "string" ? sf.text : fs.readFileSync(absPath, "utf8");
      const { lines, lineStarts } = splitLines(text);

      const diags = proj.program.getSyntacticDiagnostics(absPath) || [];
      if (diags.length > 0) {
        const first = diags[0];
        const pos = typeof first.pos === "number" ? first.pos : (first.start ?? 0);
        const line = typeof first.line === "number" ? first.line + 1 : offsetToLine(lineStarts, pos);
        const detail = formatDiagMessage(first, null);
        syntaxErrors.push({
          rel_path: relPath,
          message: `TypeScript/JavaScript syntax error prevents AST analysis (near L${line}): ${detail}`,
        });
        continue;
      }

      const specs = collectStaticImportSpecs(sf, SK, text, lines, lineStarts);
      let symbols = [];
      if (specs.length > 0 && proj.checker && typeof proj.checker.getSymbolAtLocation === "function") {
        const specNodes = specs.map((entry) => entry.specNode);
        const resolved = proj.checker.getSymbolAtLocation(specNodes);
        symbols = Array.isArray(resolved)
          ? resolved
          : specNodes.map((node) => proj.checker.getSymbolAtLocation(node));
      }

      const imports = [];
      for (let idx = 0; idx < specs.length; idx += 1) {
        const internalRel = resolveInternalFromSymbol(
          symbols[idx],
          SK,
          repoRootResolved,
          repoRootReal,
        );
        const ref = buildImportRef(specs[idx], internalRel);
        if (ref !== null) {
          imports.push(ref);
        }
      }

      filesOut[relPath] = {
        directives: extractDirectives(sf, SK),
        functions: extractFunctions(sf, SK, text, lines, lineStarts),
        imports,
      };
    }
  } finally {
    api.close();
  }

  return { files: filesOut, syntax_errors: syntaxErrors };
}

function main() {
  const rawInput = readStdin();
  const payload = JSON.parse(rawInput);
  const repoRootResolved = path.resolve(payload.repoRoot);
  const repoRootReal = safeRealpath(repoRootResolved);
  const relFiles = Array.isArray(payload.files) ? payload.files : [];

  const resolved = resolveTypeScript(repoRootResolved, payload.searchDirs);
  if (!resolved) {
    process.stderr.write("Could not resolve 'typescript' package from repoRoot or searchDirs.\n");
    process.exit(1);
  }

  const { req, tsMod } = resolved;
  const result =
    typeof tsMod.createSourceFile === "function"
      ? extractClassic(tsMod, repoRootResolved, repoRootReal, relFiles)
      : extractTs7(req, repoRootResolved, repoRootReal, relFiles);

  process.stdout.write(JSON.stringify(result));
}

main();
