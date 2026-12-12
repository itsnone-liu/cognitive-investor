import { AclSandbox, workspaceWriteSid, tempWriteSid } from "@deepseek-ai/dsh-sandbox-windows-acl";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const workspaceRoot = "D:\\dsh\\ci\\cognitive-investor";
const tempDir = mkdtempSync(join(tmpdir(), "dsh-"));
const sandbox = new AclSandbox({
  writableDirs: [workspaceRoot],
  tempDir,
  writeSid: workspaceWriteSid(workspaceRoot),
  tempWriteSid: tempWriteSid(tempDir),
  mode: "workspace-write",
  manageDacls: true,
});
try {
  await sandbox.init();
  console.log("init OK");
  const child = sandbox.spawn({
    command: "cmd.exe",
    args: ["/c", "echo SANDBOX_CMD_OK && dir /b | findstr /c:.gitignore"],
    cwd: workspaceRoot,
  });
  const { stdout, stderr, exitCode } = await child.wait();
  console.log("child exit:", exitCode);
  console.log("stdout:", stdout.toString().trim());
  if (stderr.toString().trim()) console.log("stderr:", stderr.toString().trim());
  sandbox.dispose();
} catch (e) {
  console.log("FAIL:", e && e.message ? e.message : String(e));
}
rmSync(tempDir, { recursive: true, force: true });
