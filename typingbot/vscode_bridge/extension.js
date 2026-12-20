const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

let server = null;
let bridgeFile = process.env.WORKERBEE_BRIDGE_FILE || process.env.TYPINGBOT_BRIDGE_FILE || path.join(os.homedir(), ".workerbee", "bridge.json");

function norm(s) {
  return s.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
}

function editorState(editor) {
  const doc = editor.document;
  const pos = editor.selection.active;
  const start = new vscode.Position(0, 0);
  const lastLine = doc.lineCount - 1;
  const end = doc.lineAt(lastLine).range.end;
  const before = norm(doc.getText(new vscode.Range(start, pos)));
  const after = norm(doc.getText(new vscode.Range(pos, end)));
  return {
    file: doc.uri.fsPath,
    text: before + after,
    offset: before.length,
    line: pos.line + 1,
    col: pos.character + 1,
    dirty: doc.isDirty,
    selections: editor.selections.length,
    hasSelection: !editor.selection.isEmpty,
  };
}

function positionAtNormOffset(doc, targetOffset) {
  const raw = doc.getText();
  let normCount = 0;
  let rawIdx = 0;
  while (rawIdx < raw.length && normCount < targetOffset) {
    if (raw[rawIdx] === "\r" && raw[rawIdx + 1] === "\n") {
      rawIdx += 2;
      normCount += 1;
    } else {
      rawIdx += 1;
      normCount += 1;
    }
  }
  return doc.positionAt(rawIdx);
}

function readBody(req) {
  return new Promise((resolve) => {
    let data = "";
    req.on("data", (c) => (data += c));
    req.on("end", () => {
      try {
        resolve(data ? JSON.parse(data) : {});
      } catch {
        resolve({});
      }
    });
  });
}

function activate() {
  if (!bridgeFile) {
    return;
  }
  const token = crypto.randomBytes(16).toString("hex");
  server = http.createServer(async (req, res) => {
    if (req.headers["x-token"] !== token) {
      res.writeHead(403);
      res.end("forbidden");
      return;
    }
    const send = (code, obj) => {
      res.writeHead(code, { "Content-Type": "application/json" });
      res.end(JSON.stringify(obj));
    };
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      send(200, { active: false });
      return;
    }
    try {
      if (req.method === "GET" && req.url === "/state") {
        send(200, { active: true, ...editorState(editor) });
      } else if (req.method === "POST" && req.url === "/cursor") {
        const body = await readBody(req);
        const target = positionAtNormOffset(editor.document, Number(body.offset || 0));
        editor.selection = new vscode.Selection(target, target);
        editor.revealRange(new vscode.Range(target, target));
        send(200, { ok: true, ...editorState(editor) });
      } else if (req.method === "GET" && req.url === "/completions") {
        const doc = editor.document;
        const pos = editor.selection.active;
        const list = await vscode.commands.executeCommand(
          "vscode.executeCompletionItemProvider",
          doc.uri,
          pos
        );
        const items = Array.isArray(list) ? list : (list && list.items) || [];
        const out = items.slice(0, 20).map((it) => {
          const label = typeof it.label === "string" ? it.label : (it.label && it.label.label) || "";
          const ins = typeof it.insertText === "string"
            ? it.insertText
            : (it.insertText && it.insertText.value) || label;
          return { label, insertText: ins, sortText: it.sortText || label };
        });
        send(200, { items: out });
      } else if (req.method === "POST" && req.url === "/sync") {
        const body = await readBody(req);
        const doc = editor.document;
        const full = new vscode.Range(
          new vscode.Position(0, 0),
          doc.lineAt(doc.lineCount - 1).range.end
        );
        await editor.edit((eb) => eb.replace(full, String(body.text || "")), {
          undoStopBefore: false,
          undoStopAfter: false,
        });
        const target = positionAtNormOffset(editor.document, Number(body.offset || 0));
        editor.selection = new vscode.Selection(target, target);
        send(200, { ok: true, ...editorState(editor) });
      } else if (req.method === "POST" && req.url === "/save") {
        const body = await readBody(req);
        const doc = editor.document;
        fs.writeFileSync(doc.uri.fsPath, String(body.text || ""), "utf8");
        await vscode.commands.executeCommand("workbench.action.files.revert");
        send(200, { ok: true, ...editorState(vscode.window.activeTextEditor || editor) });
      } else if (req.method === "POST" && req.url === "/open") {
        const body = await readBody(req);
        const filePath = String(body.file || "");
        const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(filePath));
        const shown = await vscode.window.showTextDocument(doc, { preview: false, preserveFocus: false });
        send(200, { ok: true, ...editorState(shown) });
      } else {
        send(404, { error: "not found" });
      }
    } catch (err) {
      send(500, { error: String(err) });
    }
  });

  server.listen(0, "127.0.0.1", () => {
    const addr = server.address();
    fs.mkdirSync(path.dirname(bridgeFile), { recursive: true });
    fs.writeFileSync(
      bridgeFile,
      JSON.stringify({ port: addr.port, token, pid: process.pid }),
      "utf-8"
    );
  });
}

function deactivate() {
  if (server) {
    try {
      server.close();
    } catch {}
    server = null;
  }
  if (bridgeFile && fs.existsSync(bridgeFile)) {
    try {
      fs.unlinkSync(bridgeFile);
    } catch {}
  }
}

module.exports = { activate, deactivate };
