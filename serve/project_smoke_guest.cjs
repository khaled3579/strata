"use strict";

const fs = require("node:fs");
const path = require("node:path");
const http = require("node:http");
const {execFileSync, spawn} = require("node:child_process");
const {setTimeout: delay} = require("node:timers/promises");

function launchApp(input, work, settings, port = 4173) {
  const [tool, ...args] = settings.argv;
  const node = path.join(input, "Node/node.exe");
  const python = path.join(settings.pythonHome || path.join(input, "Python"), "python.exe");
  const commands = {node: [node], npm: [node, path.join(input, "npm/bin/npm-cli.js")], python: [python, "-E", "-s", "-X", "utf8"]};
  if (tool !== "exe" && !Object.hasOwn(commands, tool)) throw Error("Unsupported launch tool.");
  const cwd = path.join(work, settings.cwd);
  const [program, ...prefix] = tool === "exe" ? [path.join(cwd, args.shift())] : commands[tool];
  return spawn(program, [...prefix, ...args.map(arg => arg.replaceAll("{port}", String(port)))], {
    cwd, windowsHide: settings.mode !== "desktop",
    env: {...process.env, HOST: "127.0.0.1", PORT: String(port), CI: "true", npm_config_offline: "true",
      PATH: [path.dirname(node), path.dirname(python), process.env.PATH].join(path.delimiter)},
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function completion(child) {
  return new Promise((resolve, reject) => {
    child.once("error", reject);
    child.once("close", (code, signal) => resolve({code, signal}));
  });
}

function capture(streams) {
  let output = "";
  for (const stream of streams) {
    stream.setEncoding("utf8");
    stream.on("data", text => { output = (output + text).slice(-1600); });
  }
  return () => output.trim();
}

function windowProbe(input, pid) {
  const powershell = path.join(process.env.SystemRoot, "System32/WindowsPowerShell/v1.0/powershell.exe");
  return spawn(powershell, ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
    path.join(input, "window.ps1"), String(pid)], {windowsHide: true, stdio: ["ignore", "pipe", "pipe"]});
}

async function startup(input, work, settings, {start = launchApp, findWindow = windowProbe, timeout = 15000} = {}) {
  let app, probe, timer;
  let logs = () => "";
  const annotate = message => [message, logs()].filter(Boolean).join("\n");
  try {
    app = start(input, work, settings);
    logs = capture([app.stdout, app.stderr]);
    let done = completion(app);
    if (settings.mode === "desktop" && app.pid) {
      probe = findWindow(input, app.pid);
      const readProbe = capture([probe.stdout]);
      const readError = capture([probe.stderr]);
      done = Promise.race([done, completion(probe).then(({code}) => {
        if (code === 0) return {title: JSON.parse(readProbe()).title};
        if (code === 1) return {noWindow: true};
        throw Error(readError() || "The desktop window probe could not run.");
      })]);
    }
    const result = await Promise.race([done, new Promise(resolve => { timer = setTimeout(() => resolve({timedOut: true}), timeout); })]);
    if (result.timedOut || result.noWindow) return {status: "failed", output: annotate(settings.mode === "desktop"
      ? "No visible application window appeared within the startup limit." : "The command did not finish within the startup limit.")};
    if (Object.hasOwn(result, "title")) return {status: "passed", title: result.title};
    const exit = Number.isInteger(result.code) ? {exit_code: result.code} : {};
    if (settings.mode === "cli" && result.code === 0) return {status: "passed", ...exit};
    return {status: "failed", ...exit, output: annotate(settings.mode === "desktop"
      ? `The application exited (${result.code ?? result.signal}) before displaying a window.`
      : `The command exited with ${result.code ?? result.signal}.`)};
  } catch (err) {
    return {status: "setup_failed", output: annotate(err.message)};
  } finally {
    clearTimeout(timer);
    if (probe) probe.kill();
    if (app) app.kill();
  }
}

async function smoke(input, work, port = 4173, browserPath, settings = JSON.parse(fs.readFileSync(path.join(input, "launch.json"), "utf8"))) {
  const origin = `http://127.0.0.1:${port}`;
  const url = new URL(settings.page, origin);
  const report = {status: "setup_failed", page: url.pathname, browser_errors: []};
  let browser, app, staticServer, launchError = "";
  let logs = () => "";
  function error(message) {
    if (report.browser_errors.length < 5) report.browser_errors.push(String(message).slice(0, 600));
  }
  try {
    const {chromium} = require(path.join(input, "Playwright"));
    browser = await chromium.launch({headless: true, executablePath: browserPath, timeout: 12000, chromiumSandbox: true,
      args: ["--disable-background-networking", "--no-proxy-server"]});
    report.status = "failed";
    if (settings.static) {
      const root = path.resolve(work, settings.static);
      const types = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".mjs": "text/javascript",
        ".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
        ".jpg": "image/jpeg", ".webp": "image/webp", ".wasm": "application/wasm"};
      staticServer = http.createServer((req, res) => {
        try {
          const name = decodeURIComponent(new URL(req.url, origin).pathname);
          const filename = fs.realpathSync(path.resolve(root, "." + (name.endsWith("/") ? name + "index.html" : name)));
          const relative = path.relative(root, filename);
          if (relative.startsWith("..") || path.isAbsolute(relative) || !fs.statSync(filename).isFile()) throw Error();
          res.setHeader("Content-Type", types[path.extname(filename)] || "application/octet-stream");
          const stream = fs.createReadStream(filename);
          stream.on("error", () => res.destroy());
          stream.pipe(res);
        } catch {
          res.writeHead(404).end("Not found");
        }
      });
      await new Promise((resolve, reject) => {
        staticServer.once("error", reject);
        staticServer.listen(port, "127.0.0.1", resolve);
      });
    } else {
      app = launchApp(input, work, settings, port);
      app.on("error", err => { launchError = err.message; });
      logs = capture([app.stdout, app.stderr]);
    }
    const page = await browser.newPage({serviceWorkers: "block"});
    await page.route("**/*", route => {
      const address = new URL(route.request().url());
      return address.origin === origin || ["data:", "blob:"].includes(address.protocol) ? route.continue() : route.abort();
    });
    const until = Date.now() + 15000;
    while (true) {
      try {
        await fetch(url, {method: "HEAD", redirect: "manual", signal: AbortSignal.timeout(800)});
        break;
      } catch {
        if (Date.now() >= until || launchError || (app && app.exitCode !== null)) {
          throw Error("The application did not start on " + origin + ". " + (launchError || logs()));
        }
        await delay(250);
      }
    }
    page.on("pageerror", err => error(err.message));
    page.on("console", msg => { if (msg.type() === "error") error(msg.text()); });
    page.on("response", res => {
      if (res.status() >= 400 && !res.request().isNavigationRequest()) error(`HTTP ${res.status()} ${new URL(res.url()).pathname}`);
    });
    const response = await page.goto(url.href, {waitUntil: "domcontentloaded", timeout: 10000});
    report.http = response?.status();
    if (!response?.ok()) throw Error(`The home page returned HTTP ${report.http ?? "unknown"}.`);
    await page.waitForFunction(() => {
      const body = document.body;
      return body && body.getBoundingClientRect().height > 0 && (
        body.innerText.trim() || [...body.querySelectorAll("img, svg, canvas, video, iframe")].some(el => {
          const bounds = el.getBoundingClientRect();
          return bounds.width > 0 && bounds.height > 0 && getComputedStyle(el).visibility === "visible";
        })
      );
    }, null, {timeout: 6000});
    await delay(750);
    report.title = await page.title();
    if (!report.browser_errors.length) report.status = "passed";
  } catch (err) {
    report.output = String(err.message || err).slice(0, 1800);
  } finally {
    if (app) app.kill();
    if (browser) await browser.close();
    if (staticServer) staticServer.close();
  }
  return report;
}

if (require.main === module) {
  const input = __dirname;
  const root = path.dirname(input);
  const work = path.join(root, "Work");
  (async () => {
    let report;
    try {
      fs.cpSync(path.join(input, "Project"), work, {recursive: true});
      const settings = JSON.parse(fs.readFileSync(path.join(input, "launch.json"), "utf8"));
      if (settings.argv?.[0] === "python") {
        settings.pythonHome = path.join(root, "Python");
        fs.mkdirSync(settings.pythonHome);
        const archive = path.join(root, "Python.zip");
        fs.copyFileSync(path.join(input, "Python.zip"), archive);
        const tar = path.join(process.env.SystemRoot, "System32", "tar.exe");
        execFileSync(tar, ["-xf", archive, "-C", settings.pythonHome], {windowsHide: true, timeout: 30000});
        fs.unlinkSync(archive);
      }
      if (settings.mode === "desktop" || settings.mode === "cli") {
        report = await startup(input, work, settings);
      } else {
        const bases = [process.env["ProgramFiles(x86)"], process.env.ProgramFiles].filter(Boolean);
        const browser = [settings.browser && path.join(input, "Browser", settings.browser),
          ...bases.map(base => path.join(base, "Microsoft/Edge/Application/msedge.exe"))].filter(Boolean).find(fs.existsSync);
        report = browser ? await smoke(input, work, 4173, browser, settings) :
          {status: "setup_failed", output: "Microsoft Edge is unavailable in Windows Sandbox."};
      }
    } catch (err) {
      report = {status: "setup_failed", output: String(err.message || err).slice(0, 1600)};
    }
    fs.writeFileSync(path.join(root, "Result/report.json"), JSON.stringify(report));
  })();
}
module.exports = {smoke, startup};
