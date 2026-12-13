#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Host regression test for apple_mtd detach use-after-free protection (H2).

Extracts amtd_get_device(), amtd_put_device(), amtd_detach(), and
amtd_reserved_detach() directly from apple_mtd.c and verifies:
  1. Detach returns -EBUSY (never frees or unregisters) while open_count > 0.
  2. Concurrent _get_device() during unregister is rejected with -ENODEV.
  3. Unregister failure clears detaching cleanly without freeing.
  4. Detach succeeds and frees once open_count drops back to 0.
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "patches/files/drivers/mtd/nand/apple/apple_mtd.c"


def extract_fn(text: str, name: str) -> str:
    m = re.search(r"^static [^\n]*\b" + re.escape(name) + r"\(", text, re.M)
    assert m, f"function {name} not found"
    start = text.index("{", m.start())
    end, depth = start + 1, 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[m.start():end]


class AppleMtdDetachTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        src = SRC.read_text()
        harness = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

typedef int spinlock_t;
#define spin_lock_irqsave(l, f) do { (void)(l); (f) = 0; } while (0)
#define spin_unlock_irqrestore(l, f) do { (void)(l); (void)(f); } while (0)
#define WARN_ON(x) (!!(x))

struct mtd_info { void *priv; };
struct amtd {
    struct mtd_info mtd;
    spinlock_t open_lock;
    unsigned int open_count;
    bool detaching;
};

static struct amtd *amtd_attached;
static struct amtd *amtd_reserved_attached;
static int unreg_calls, free_calls, unreg_rc;
static int try_open_during_unreg, open_during_unreg_rc;

static int amtd_get_device(struct mtd_info *mtd);

static int mtd_device_unregister(struct mtd_info *mtd) {
    unreg_calls++;
    if (try_open_during_unreg)
        open_during_unreg_rc = amtd_get_device(mtd);
    return unreg_rc;
}

static void amtd_free(struct amtd *m) {
    (void)m;
    free_calls++;
}
"""
        for fn in ("amtd_get_device", "amtd_put_device",
                   "amtd_detach", "amtd_reserved_detach"):
            harness += extract_fn(src, fn) + "\n"
        harness += r"""
int main(void) {
    struct amtd a = {0}, r = {0};
    a.mtd.priv = &a;
    r.mtd.priv = &r;
    amtd_attached = &a;
    amtd_reserved_attached = &r;

    /* 1. Open both devices; both detach paths must refuse with -EBUSY. */
    assert(amtd_get_device(&a.mtd) == 0);
    assert(amtd_get_device(&r.mtd) == 0);
    assert(amtd_get_device(&r.mtd) == 0);
    assert(amtd_detach() == -EBUSY);
    assert(amtd_reserved_detach() == -EBUSY);
    assert(unreg_calls == 0 && free_calls == 0);
    assert(amtd_attached == &a && amtd_reserved_attached == &r);

    /* One put on r leaves open_count == 1 -> still -EBUSY. */
    amtd_put_device(&r.mtd);
    assert(amtd_reserved_detach() == -EBUSY);
    assert(unreg_calls == 0 && free_calls == 0);

    /* 2. Failed unregister clears detaching without freeing. */
    amtd_put_device(&r.mtd);
    unreg_rc = -EIO;
    try_open_during_unreg = 1;
    assert(amtd_reserved_detach() == -EIO);
    assert(open_during_unreg_rc == -ENODEV);
    assert(r.detaching == false && amtd_reserved_attached == &r && free_calls == 0);

    /* 3. Clean detach succeeds once open_count == 0, blocking concurrent opens. */
    unreg_rc = 0;
    open_during_unreg_rc = 0;
    assert(amtd_reserved_detach() == 0);
    assert(open_during_unreg_rc == -ENODEV);
    assert(amtd_reserved_attached == NULL && free_calls == 1);

    amtd_put_device(&a.mtd);
    assert(amtd_detach() == 0);
    assert(amtd_attached == NULL && free_calls == 2);

    puts("PASS apple_mtd detach UAF protection");
    return 0;
}
"""
        cls.tmp = tempfile.TemporaryDirectory()
        p = Path(cls.tmp.name)
        (p / "test_mtd.c").write_text(harness)
        cls.exe = p / "test_mtd"
        subprocess.run(
            ["gcc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
             "-fsanitize=undefined", "-fno-sanitize-recover=all",
             str(p / "test_mtd.c"), "-o", str(cls.exe)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_detach_uaf_protection(self):
        r = subprocess.run([str(self.exe)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
