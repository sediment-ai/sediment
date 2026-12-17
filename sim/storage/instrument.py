# SPDX-License-Identifier: AGPL-3.0-or-later
"""Instrument an unpacked PostgreSQL 17.12 source tree for disposable macOS probes."""

import hashlib
import re
import tarfile
from pathlib import Path

SHA256 = "9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55"
BACKEND = Path("postgresql-17.12/src/backend")
DISK = r"""
#include <libproc.h>
#include <unistd.h>
#include <sys/resource.h>

static uint64
probe_read_bytes(void)
{
    struct rusage_info_v2 usage;
    if (proc_pid_rusage(getpid(), RUSAGE_INFO_V2, (rusage_info_t *)&usage))
        elog(ERROR, "disk accounting unavailable");
    return usage.ri_diskio_bytesread;
}
"""
DECODE = r"""
#include <unistd.h>
#include "varatt.h"
static struct varlena *
probe_expansion(struct varlena *value)
{
    fprintf(stderr, "sed524 %d decode %u\n", getpid(), (unsigned) VARSIZE_ANY_EXHDR(value));
    return value;
}
"""


def instrument():
    archive = Path("postgresql-17.12.tar.bz2")
    if BACKEND.exists() or hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise ValueError("need fresh verified PostgreSQL source")
    with tarfile.open(archive) as src:
        src.extractall(filter="data")
    md = BACKEND / "storage/smgr/md.c"
    text = md.read_text()
    start = text.index("nbytes = FileReadV", text.index("mdreadv(SMgrRelation"))
    end = text.index(";", start) + 1
    body = rf"""{{
                uint64 before = probe_read_bytes();
                int saved;
                uint64 delta;
                {text[start:end]}
                saved = errno;
                delta = probe_read_bytes() - before;
                if (delta)
                    fprintf(stderr, "sed524 %d io %u %llu\n", getpid(),
                        reln->smgr_rlocator.locator.relNumber, (unsigned long long) delta);
                errno = saved;
            }}"""
    md.write_text(
        (text[:start] + body + text[end:]).replace(
            '#include "postgres.h"', '#include "postgres.h"\n' + DISK
        )
    )
    toast = BACKEND / "access/common/detoast.c"
    text, n = re.subn(
        r"return ((?:pglz|lz4)_decompress_datum(?:_slice)?\(.*?\));",
        r"return probe_expansion(\1);",
        toast.read_text(),
    )
    if n != 4:
        raise ValueError("unexpected decoder paths")
    toast.write_text(
        text.replace('#include "postgres.h"', '#include "postgres.h"\n' + DECODE)
    )


if __name__ == "__main__":
    instrument()
