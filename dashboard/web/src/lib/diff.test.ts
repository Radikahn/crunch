import { describe, expect, it } from 'vitest'
import { parseUnifiedDiff } from './diff'

const DIFF = `diff --git a/app/auth.py b/app/auth.py
--- a/app/auth.py
+++ b/app/auth.py
@@ -1,3 +1,4 @@
-from fastapi import APIRouter
+import math
+from fastapi import APIRouter, Request
 from pydantic import BaseModel
@@ -10,2 +11,2 @@ def login
 x = 1
-y = 2
+y = 3
diff --git a/app/new.py b/app/new.py
new file mode 100644
--- /dev/null
+++ b/app/new.py
@@ -0,0 +1,2 @@
+a = 1
+b = 2
diff --git a/old.txt b/old.txt
deleted file mode 100644
--- a/old.txt
+++ /dev/null
@@ -1 +0,0 @@
-gone
`

describe('parseUnifiedDiff', () => {
  const files = parseUnifiedDiff(DIFF)
  it('splits files and detects status', () => {
    expect(files.map((f) => [f.newPath, f.status])).toEqual([
      ['app/auth.py', 'modified'],
      ['app/new.py', 'added'],
      ['old.txt', 'deleted'],
    ])
  })
  it('counts and numbers lines across hunks', () => {
    const [auth] = files
    expect(auth.additions).toBe(3)
    expect(auth.deletions).toBe(2)
    expect(auth.hunks).toHaveLength(2)
    expect(auth.hunks[0].lines[0]).toEqual({ type: 'del', oldNo: 1, newNo: null, text: 'from fastapi import APIRouter' })
    expect(auth.hunks[0].lines[2]).toEqual({ type: 'add', oldNo: null, newNo: 2, text: 'from fastapi import APIRouter, Request' })
    expect(auth.hunks[0].lines[3]).toEqual({ type: 'ctx', oldNo: 2, newNo: 3, text: 'from pydantic import BaseModel' })
    expect(auth.hunks[1].lines.map((l) => [l.oldNo, l.newNo])).toEqual([[10, 11], [11, null], [null, 12]])
  })
  it('handles plain diffs without git headers and renames', () => {
    const plain = parseUnifiedDiff('--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-a\n+b\n')
    expect(plain[0]).toMatchObject({ newPath: 'x.txt', additions: 1, deletions: 1, status: 'modified' })
    const renamed = parseUnifiedDiff('diff --git a/a.py b/b.py\nrename from a.py\nrename to b.py\n')
    expect(renamed[0]).toMatchObject({ oldPath: 'a.py', newPath: 'b.py', status: 'renamed' })
  })
  it('returns nothing for an empty diff', () => {
    expect(parseUnifiedDiff('')).toEqual([])
  })
})
