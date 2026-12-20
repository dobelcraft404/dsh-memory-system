// Grant a DSH workspace-write sandbox SID write access to explicit directories.
// Usage: node grant-write-acl.mjs <workspace-dir> <target-dir> [<target-dir> ...]
const appdata = process.env.APPDATA;
if (!appdata) {
  console.error('APPDATA is not set; this helper targets the Windows DSH installation.');
  process.exit(2);
}

const base = `file:///${appdata.replace(/\\/g, '/')}/npm/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/`;
const { AclWriteGrant, workspaceWriteSid } = await import(base + 'dsh-sandbox-windows-acl/lib/index.js');

const [workspace, ...targets] = process.argv.slice(2);
if (!workspace || targets.length === 0) {
  console.error('usage: node grant-write-acl.mjs <workspace-dir> <target-dir> [...]');
  process.exit(2);
}

const sid = workspaceWriteSid(workspace);
console.log('workspace write SID =', sid);
const grant = AclWriteGrant.create(sid);
try {
  for (const target of targets) {
    grant.add(target, true);
    console.log('granted', target);
  }
  console.log('done');
} catch (error) {
  console.error('failed:', error && error.message ? error.message : error);
  process.exitCode = 1;
}
