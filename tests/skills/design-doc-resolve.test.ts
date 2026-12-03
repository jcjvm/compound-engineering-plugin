import { spawnSync } from "child_process"
import { chmodSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "fs"
import { tmpdir } from "os"
import path from "path"
import { afterAll, describe, expect, test } from "bun:test"
import { isolatedGitEnv } from "./helpers/packs-fixtures"

const RESOLVER = path.join(process.cwd(), "skills/ce-code-review/scripts/design-doc-resolve.py")

const scratch = mkdtempSync(path.join(tmpdir(), "ce-design-doc-resolve-"))
afterAll(() => rmSync(scratch, { recursive: true, force: true }))

let counter = 0
function tempDir(name: string): string {
  const dir = path.join(scratch, `${name}-${counter++}`)
  mkdirSync(dir, { recursive: true })
  return dir
}

function git(cwd: string, ...args: string[]): void {
  const res = spawnSync("git", args, { cwd, encoding: "utf8", env: isolatedGitEnv })
  if (res.status !== 0) throw new Error(`git ${args.join(" ")} failed: ${res.stderr}`)
}

function repo(remote?: string, files: Record<string, string> = {}): string {
  const dir = tempDir("repo")
  git(dir, "init", "-q")
  if (remote) git(dir, "remote", "add", "origin", remote)
  for (const [rel, body] of Object.entries(files)) {
    mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true })
    writeFileSync(path.join(dir, rel), body)
  }
  return dir
}

function listFile(body: string): string {
  const file = path.join(tempDir("list"), "design-systems.yaml")
  writeFileSync(file, body)
  return file
}

type Rec = { status: string; doc: string; name: string | null; scoped_files: string[]; local_only: boolean; reason?: string }
type Out = { records: Rec[]; errors: string[] }

function resolve(cwd: string, changed: string[], list?: string, scopeJson = false): Out {
  const env = { ...isolatedGitEnv, DESIGN_SYSTEMS_FILE: list ?? path.join(scratch, "no-such-list.yaml") }
  const args = scopeJson ? [RESOLVER, "--scope-json", "--repo", cwd] : [RESOLVER, "--repo", cwd]
  const res = spawnSync("python3", args, {
    cwd,
    encoding: "utf8",
    env,
    input: scopeJson ? JSON.stringify({ changed_files: changed }) : changed.join("\n"),
  })
  expect(res.status).toBe(0)
  return JSON.parse(res.stdout) as Out
}

const WEB_LIST = (doc: string) => `# private list
entries:
  - name: web-app
    remote: gitlab.com/acme/shop/monorepo
    paths:
      - repos/web/**
    exclude:
      - repos/web/src/features/island/**
    doc: ${doc}
    local_only: true
`

describe("design-doc-resolve", () => {
  test("a listed entry with an existing doc returns only its in-scope files", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo("git@gitlab.com:acme/shop/monorepo.git")
    const out = resolve(dir, ["repos/web/src/a.tsx", "repos/api/b.py"], listFile(WEB_LIST(doc)))
    expect(out.records).toEqual([
      { status: "listed", doc, name: "web-app", scoped_files: ["repos/web/src/a.tsx"], local_only: true },
    ])
    expect(out.errors).toEqual([])
  })

  test("changed files only under an excluded folder yield no record", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo("git@gitlab.com:acme/shop/monorepo.git")
    const out = resolve(dir, ["repos/web/src/features/island/x.tsx"], listFile(WEB_LIST(doc)))
    expect(out.records).toEqual([])
  })

  test("a listed doc that does not exist is reported missing", () => {
    const doc = path.join(scratch, "gone", "design.md")
    const dir = repo("git@gitlab.com:acme/shop/monorepo.git")
    const out = resolve(dir, ["repos/web/src/a.tsx"], listFile(WEB_LIST(doc)))
    expect(out.records).toHaveLength(1)
    expect(out.records[0].status).toBe("missing")
    expect(out.records[0].doc).toBe(doc)
    expect(out.records[0].reason).toBe("not found")
  })

  test("a listed doc that exists but cannot be read says so", () => {
    if (process.getuid?.() === 0) return
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    chmodSync(doc, 0o000)
    try {
      const dir = repo("git@gitlab.com:acme/shop/monorepo.git")
      const out = resolve(dir, ["repos/web/src/a.tsx"], listFile(WEB_LIST(doc)))
      expect(out.records[0].status).toBe("missing")
      expect(out.records[0].reason).toBe("not readable")
    } finally {
      chmodSync(doc, 0o644)
    }
  })

  test("a found doc carries no reason", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo("git@gitlab.com:acme/shop/monorepo.git")
    const out = resolve(dir, ["repos/web/src/a.tsx"], listFile(WEB_LIST(doc)))
    expect(out.records[0]).not.toHaveProperty("reason")
  })

  test("https and ssh forms of the same remote match", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo("https://user@gitlab.com:443/acme/shop/monorepo.git")
    const out = resolve(dir, ["repos/web/a.tsx"], listFile(WEB_LIST(doc)))
    expect(out.records[0]?.status).toBe("listed")
  })

  test("a worktree of the listed repo matches like the main checkout", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const main = repo("git@gitlab.com:acme/shop/monorepo.git", { "README.md": "x" })
    git(main, "add", ".")
    git(main, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    const wt = path.join(tempDir("wt"), "tree")
    git(main, "worktree", "add", "-q", wt)
    const out = resolve(wt, ["repos/web/a.tsx"], listFile(WEB_LIST(doc)))
    expect(out.records[0]?.status).toBe("listed")
  })

  test("an entry keyed by path matches a repo with no remote", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo()
    const list = listFile(`entries:\n  - name: local\n    path: ${dir}\n    doc: ${doc}\n`)
    const out = resolve(dir, ["app/page.tsx"], list)
    expect(out.records).toEqual([
      { status: "listed", doc, name: "local", scoped_files: ["app/page.tsx"], local_only: false },
    ])
  })

  test("an unlisted repo with a root DESIGN.md falls back to it", () => {
    const dir = repo("git@github.com:acme/site.git", { "DESIGN.md": "# Design\n" })
    const out = resolve(dir, ["app/page.tsx"])
    expect(out.records).toEqual([
      { status: "fallback", doc: path.join(dir, "DESIGN.md"), name: null, scoped_files: ["app/page.tsx"], local_only: false },
    ])
    expect(out.errors).toEqual([])
  })

  test("a design doc below the root is never a fallback", () => {
    const dir = repo("git@github.com:acme/site.git", { "docs/feature/DESIGN.md": "# Spec\n" })
    expect(resolve(dir, ["app/page.tsx"]).records).toEqual([])
  })

  test("a listed repo does not also fall back to its root doc", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo("git@gitlab.com:acme/shop/monorepo.git", { "design.md": "# Root\n" })
    const out = resolve(dir, ["repos/api/b.py"], listFile(WEB_LIST(doc)))
    expect(out.records).toEqual([])
  })

  test("a malformed list is reported and the root fallback still applies", () => {
    const dir = repo("git@github.com:acme/site.git", { "design.md": "# Design\n" })
    const out = resolve(dir, ["app/page.tsx"], listFile("entries:\n  - name: broken\n    paths: [unclosed\n"))
    expect(out.errors.length).toBeGreaterThan(0)
    expect(out.records[0]?.status).toBe("fallback")
    // The broken list may have hidden a local_only entry, so the fallback fails closed.
    expect(out.records[0]?.local_only).toBe(true)
  })

  test("trailing comments on values are not part of the value", () => {
    const doc = path.join(tempDir("doc"), "design.md")
    writeFileSync(doc, "# Design\n")
    const dir = repo("git@gitlab.com:acme/shop/monorepo.git")
    const list = listFile(`entries:
  - name: web-app  # main app
    remote: gitlab.com/acme/shop/monorepo   # origin
    paths: [repos/web/**]  # web only
    doc: "${doc}"  # private
    local_only: true  # keep local
`)
    const out = resolve(dir, ["repos/web/a.tsx"], list)
    expect(out.errors).toEqual([])
    expect(out.records).toEqual([
      { status: "listed", doc, name: "web-app", scoped_files: ["repos/web/a.tsx"], local_only: true },
    ])
  })

  test("a symlinked root design doc is never a fallback", () => {
    const outside = path.join(tempDir("outside"), "secret.md")
    writeFileSync(outside, "# Not the repo's\n")
    const dir = repo("git@github.com:acme/site.git")
    symlinkSync(outside, path.join(dir, "DESIGN.md"))
    expect(resolve(dir, ["app/page.tsx"]).records).toEqual([])
  })

  test("--scope-json reads changed_files from review-scope output", () => {
    const dir = repo("git@github.com:acme/site.git", { "design.md": "# Design\n" })
    const out = resolve(dir, ["app/$(touch pwned).tsx"], undefined, true)
    expect(out.records[0]?.scoped_files).toEqual(["app/$(touch pwned).tsx"])
    expect(out.errors).toEqual([])
  })
})
