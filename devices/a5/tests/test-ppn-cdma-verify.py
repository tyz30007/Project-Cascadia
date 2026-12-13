#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Host test for the apple_ppn CDMA-vs-PIO cross-check tie-break.

Compiles the real cdma_verify_page() (and first_diff()) from apple_ppn.c
against a scripted read_page_pio() and checks:
  1. CDMA and PIO agree: the CDMA copy stays, one PIO read, CDMA stays on.
  2. CDMA bad, two PIO reads agree: the PIO copy replaces it (data, meta,
     status) and CDMA goes off for the boot.
  3. The two PIO reads disagree (whichever one matches CDMA): the read fails
     with -EIO so the caller retries, CDMA stays on, the event is counted and
     logged rate-limited.
  4. Errors: a failed first PIO read keeps the old fail-safe (error out, CDMA
     off, no second read); a failed second PIO read fails the read with its
     error; a status-only disagreement between the PIO reads is unstable too.
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APPLE = ROOT / "patches/files/drivers/mtd/nand/apple"
SRC = APPLE / "apple_ppn.c"
SFTL_H = APPLE / "sftl.h"


def extract_fn(text: str, name: str) -> str:
    m = re.search(r"^static [^\n]*\b" + re.escape(name) + r"\(", text, re.M)
    assert m, f"function {name} not found"
    start = text.index("{", m.start())
    end, depth = start + 1, 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[m.start():end]


def extract_define(text: str, name: str) -> str:
    m = re.search(r"^#define\s+" + re.escape(name) + r"\s+(.+)$", text, re.M)
    assert m, f"#define {name} not found"
    return f"#define {name} {m.group(1).strip()}\n"


HARNESS_HEAD = r"""
#include <assert.h>
#include <errno.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;

struct device { int unused; };
struct ppn_bus { u8 *vdata; u8 *vmeta; };
struct apple_ppn { struct device *dev; bool dma_off; };

static unsigned long dma_verified, dma_fallbacks, dma_verify_unstable;
static int n_err, n_err_rl;

__attribute__((format(printf, 2, 3)))
static void log_msg(int *counter, const char *fmt, ...)
{
    va_list ap;

    (*counter)++;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
}
#define dev_err(dev, ...) ((void)(dev), log_msg(&n_err, __VA_ARGS__))
#define dev_err_ratelimited(dev, ...) ((void)(dev), log_msg(&n_err_rl, __VA_ARGS__))

/* Scripted PIO reads: each fills the buffers with a byte pattern. */
struct pio_step { int ret; u8 status; u8 data; u8 meta; int flip_at; };
static struct pio_step script[4];
static int n_pio, n_script;
static u8 *last_pio_data;

static int read_page_pio(struct apple_ppn *p, unsigned int bank, unsigned int block,
                         unsigned int page, bool slc, u8 *data, u8 *meta, u8 *status)
{
    const struct pio_step *s;

    (void)p; (void)bank; (void)block; (void)page; (void)slc;
    assert(n_pio < n_script);
    s = &script[n_pio++];
    last_pio_data = data;
    if (s->ret)
        return s->ret;
    *status = s->status;
    if (s->status & ST_GENERAL_ERR)
        return 0;       /* as the driver: no DATA_OUT after a general error */
    memset(data, s->data, SFTL_PAGE_SIZE);
    memset(meta, s->meta, SFTL_META_PAGE);
    if (s->flip_at >= 0)
        data[s->flip_at] ^= 0x01;
    return 0;
}
"""

HARNESS_MAIN = r"""
static u8 data[SFTL_PAGE_SIZE], meta[SFTL_META_PAGE];
static u8 vdata[SFTL_PAGE_SIZE], vmeta[SFTL_META_PAGE];
static struct device dev;
static struct ppn_bus bus = { vdata, vmeta };
static struct apple_ppn ppn = { &dev, false };

static void reset(u8 dma_data, u8 dma_meta, int dma_flip)
{
    memset(data, dma_data, sizeof(data));
    memset(meta, dma_meta, sizeof(meta));
    if (dma_flip >= 0)
        data[dma_flip] ^= 0x01;
    memset(vdata, 0xee, sizeof(vdata));
    memset(vmeta, 0xee, sizeof(vmeta));
    ppn.dma_off = false;
    dma_verified = dma_fallbacks = dma_verify_unstable = 0;
    n_err = n_err_rl = 0;
    n_pio = n_script = 0;
    last_pio_data = NULL;
}

static void add(int ret, u8 status, u8 d, u8 m, int flip_at)
{
    script[n_script++] = (struct pio_step){ ret, status, d, m, flip_at };
}

static int run(u8 *status)
{
    return cdma_verify_page(&ppn, &bus, 2, 1000, 7, true, data, meta, status);
}

static bool all(const u8 *b, unsigned int n, u8 v)
{
    for (unsigned int i = 0; i < n; i++)
        if (b[i] != v)
            return false;
    return true;
}

int main(void)
{
    u8 st;
    int r;

    /* 1. match */
    reset(0xa5, 0x11, -1);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == 0 && st == SFTL_ST_OK && n_pio == 1);
    assert(!ppn.dma_off && dma_verified == 1 && dma_fallbacks == 0);
    assert(dma_verify_unstable == 0 && n_err == 0 && n_err_rl == 0);
    assert(all(data, SFTL_PAGE_SIZE, 0xa5) && all(meta, SFTL_META_PAGE, 0x11));
    puts("ok 1 match");

    /* 2a. one bad CDMA bit, two equal PIO reads: PIO wins, CDMA off */
    reset(0xa5, 0x11, 4097);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == 0 && st == SFTL_ST_OK && n_pio == 2);
    assert(ppn.dma_off && dma_fallbacks == 1 && dma_verified == 0);
    assert(dma_verify_unstable == 0);
    assert(last_pio_data == data);  /* second read lands in the caller's buffer */
    assert(all(data, SFTL_PAGE_SIZE, 0xa5) && all(meta, SFTL_META_PAGE, 0x11));
    assert(n_err == 1 && n_err_rl == 1);
    puts("ok 2a DMA bad / PIO stable");

    /* 2b. meta-only CDMA mismatch, PIO stable */
    reset(0xa5, 0x12, -1);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == 0 && ppn.dma_off && all(meta, SFTL_META_PAGE, 0x11));
    puts("ok 2b meta mismatch / PIO stable");

    /* 2c. status-only mismatch (refresh due), PIO stable: PIO status kept */
    reset(0xa5, 0x11, -1);
    add(0, SFTL_ST_REFRESH, 0xa5, 0x11, -1);
    add(0, SFTL_ST_REFRESH, 0xa5, 0x11, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == 0 && st == SFTL_ST_REFRESH && ppn.dma_off && n_pio == 2);
    puts("ok 2c status mismatch / PIO stable");

    /* 3a. PIO unstable: 2nd PIO read matches CDMA, 1st does not -> -EIO */
    reset(0xa5, 0x11, -1);
    add(0, SFTL_ST_OK, 0xa5, 0x11, 9);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -EIO && n_pio == 2);
    assert(!ppn.dma_off && dma_fallbacks == 0 && dma_verified == 0);
    assert(dma_verify_unstable == 1 && n_err == 0 && n_err_rl == 2);
    puts("ok 3a PIO unstable (PIO1 odd one out) -> -EIO");

    /* 3b. all three reads differ -> -EIO */
    reset(0xa5, 0x11, -1);
    add(0, SFTL_ST_OK, 0xa5, 0x11, 9);
    add(0, SFTL_ST_OK, 0xa5, 0x11, 16383);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -EIO && !ppn.dma_off && dma_verify_unstable == 1);
    puts("ok 3b three different reads -> -EIO");

    /* 3c. PIO reads agree on data but not on status -> -EIO */
    reset(0xa5, 0x11, 0);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    add(0, SFTL_ST_REFRESH, 0xa5, 0x11, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -EIO && !ppn.dma_off && dma_verify_unstable == 1);
    puts("ok 3c PIO status unstable -> -EIO");

    /* 3d. second PIO read times out: its error, CDMA stays on */
    reset(0xa5, 0x11, 0);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    add(-ETIMEDOUT, 0, 0, 0, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -ETIMEDOUT && !ppn.dma_off && dma_verify_unstable == 1);
    puts("ok 3d second PIO read fails -> its error");

    /* 3e. second PIO read general error: -EIO */
    reset(0xa5, 0x11, 0);
    add(0, SFTL_ST_OK, 0xa5, 0x11, -1);
    add(0, SFTL_ST_OK | ST_GENERAL_ERR, 0, 0, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -EIO && !ppn.dma_off && dma_verify_unstable == 1);
    puts("ok 3e second PIO read general error -> -EIO");

    /* 4a. first PIO read fails: old fail-safe, no second read */
    reset(0xa5, 0x11, -1);
    add(-ETIMEDOUT, 0, 0, 0, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -ETIMEDOUT && n_pio == 1 && ppn.dma_off && dma_fallbacks == 1);
    assert(dma_verify_unstable == 0);
    puts("ok 4a first PIO read fails -> error, CDMA off");

    /* 4b. first PIO read general error */
    reset(0xa5, 0x11, -1);
    add(0, SFTL_ST_OK | ST_GENERAL_ERR, 0, 0, -1);
    st = SFTL_ST_OK;
    r = run(&st);
    assert(r == -EIO && n_pio == 1 && ppn.dma_off);
    puts("ok 4b first PIO read general error -> -EIO, CDMA off");

    puts("PASS apple_ppn CDMA verify tie-break");
    return 0;
}
"""


class PpnCdmaVerifyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        src = SRC.read_text()
        sftl = SFTL_H.read_text()
        harness = ""
        for name in ("SFTL_LBA_SIZE", "SFTL_LBAS_PER_PAGE", "SFTL_PAGE_SIZE",
                     "SFTL_META_LBA", "SFTL_META_PAGE", "SFTL_ST_OK",
                     "SFTL_ST_REFRESH"):
            harness += extract_define(sftl, name)
        harness += extract_define(src, "ST_GENERAL_ERR")
        harness += HARNESS_HEAD
        for fn in ("first_diff", "cdma_verify_page"):
            harness += extract_fn(src, fn) + "\n"
        harness += HARNESS_MAIN
        cls.tmp = tempfile.TemporaryDirectory()
        p = Path(cls.tmp.name)
        (p / "test_cdma.c").write_text(harness)
        cls.exe = p / "test_cdma"
        subprocess.run(
            ["gcc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
             "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
             str(p / "test_cdma.c"), "-o", str(cls.exe)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_tie_break(self):
        r = subprocess.run([str(self.exe)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS apple_ppn CDMA verify tie-break", r.stdout)


if __name__ == "__main__":
    unittest.main()
