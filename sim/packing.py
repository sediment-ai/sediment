# SPDX-License-Identifier: AGPL-3.0-or-later
"""Disposable physical experiment only. Never install on a service database."""

import hashlib
import json
import struct

from .capacity_storage import FIELDS, MIB
from .inference_storage import LIMIT, install_writer, join_fields, pack, unpack

STREAMS = {"F": ("ior",), "G": ("ir",), "H": ("i", "r")}
HEADER = struct.Struct(">2s32sI")
ENTRY = struct.Struct(">32sIII")
ERROR = "invalid payload block"
CUTOFF = 2048
MAXIMUM = LIMIT - HEADER.size - ENTRY.size
PAGE = 16


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


def encode(owner, stream, rows):
    records = []
    for key, values in rows:
        fields = [v if f in stream else b"" for f, v in zip("ior", values, strict=True)]
        records.append(identity(key) + join_fields(fields))
    data = HEADER.pack(b"B1", identity(*owner, stream), len(records)) + b"".join(
        records
    )
    return len(data), pack(data)


def decode(owner, stream, size, frame):
    data = unpack(frame, size)
    if len(data) < HEADER.size:
        raise ValueError(ERROR)
    version, scope, count = HEADER.unpack_from(data)
    if version != b"B1" or scope != identity(*owner, stream) or not 1 <= count <= 256:
        raise ValueError(ERROR)
    pos = HEADER.size
    result = []
    for _ in range(count):
        if pos + ENTRY.size > len(data):
            raise ValueError(ERROR)
        key, *sizes = ENTRY.unpack_from(data, pos)
        pos += ENTRY.size
        values = []
        for name, n in zip("ior", sizes, strict=True):
            if bool(n) != (name in stream) or pos + n > len(data):
                raise ValueError(ERROR)
            values.append(data[pos : pos + n])
            pos += n
        result.append((key, values))
    if pos != len(data):
        raise ValueError(ERROR)
    return result


def setup(engine, *, recent=False):
    with engine.begin() as conn:
        sql = conn.exec_driver_sql
        if not sql("show server_version").scalar().startswith("17."):
            raise ValueError("requires PostgreSQL 17")
        if sql("select exists(select from inference_calls)").scalar():
            raise ValueError("requires empty scratch database")
        sql("""create table bodies(id bigint generated always as identity primary key,
            decoded integer not null, stored integer not null, body bytea not null,
            check(stored=octet_length(body)))""")
        sql("alter table bodies alter body set storage external")
        sql("""alter table inference_calls add bid bigint references bodies,
            add rid bigint references bodies, add slot integer""")
        for f in FIELDS:
            sql(
                f"alter table inference_calls drop {f}_bytes, alter {f} drop not null, add {f}_bytes integer"
            )
        if recent:
            sql("""create table recent(inference_call_id text primary key references inference_calls,
                    input_messages text not null, raw text not null)""")
        else:
            assignments = " ".join(
                f"new.{f}_bytes:=octet_length(new.{f}::text);" for f in FIELDS
            )
            sql(f"""create function count_bytes() returns trigger language plpgsql as $$
                begin {assignments} return new; end $$""")
            sql(
                "create trigger lengths before insert on inference_calls for each row execute function count_bytes()"
            )
        for f in FIELDS:
            sql(f"alter table inference_calls alter {f}_bytes set not null")

    if recent:
        install_writer(engine, "recent", recent_range=(CUTOFF, MAXIMUM))


def batch(
    conn,
    layout,
    target=4 * MIB,
    hook=lambda stage: None,
    *,
    minimum=0,
    recent=False,
    session=None,
):
    """One transaction per group. Lock metadata before fetching any TEXT."""
    if not 0 < target <= 16 * MIB:
        raise ValueError("invalid target")
    sql = conn.exec_driver_sql
    streams = STREAMS[layout]
    if recent and (layout != "G" or minimum != CUTOFF):
        raise ValueError("recent table requires G with 2 KiB minimum")
    rows = sql(
        """select org_id,session_id,inference_call_id,input_messages_bytes,
        output_messages_bytes,raw_bytes from inference_calls where bid is null and input_messages_bytes::bigint + raw_bytes + output_messages_bytes <= %s
        and input_messages_bytes::bigint+raw_bytes >= %s
        and (%s::text is null or session_id=%s)
        order by org_id,session_id,observed_at,inference_call_id
        limit 256 for update skip locked""",
        (MAXIMUM, minimum, session, session),
    ).all()
    if not rows:
        return 0
    owner = tuple(rows[0][:2])
    keys = []
    size = HEADER.size
    for org, sid, key, i, o, r in rows:
        n = ENTRY.size + i + r + (o if layout == "F" else 0)
        if (org, sid) != owner or (keys and size + n > target):
            break
        if size + n > LIMIT:
            raise ValueError("record exceeds frame ceiling")
        keys.append(key)
        size += n
    hook("locked")
    output_column = "output_messages::text" if layout == "F" else "''::text"
    table = "recent" if recent else "inference_calls"
    source = {
        key: [v.encode() for v in fields]
        for key, *fields in sql(
            f"select inference_call_id,input_messages::text,{output_column},raw::text from {table} where inference_call_id=any(%s)",
            (keys,),
            execution_options={"storage_digest": True},
        )
    }
    if len(source) != len(keys):
        raise ValueError(ERROR)
    ordered = [(k, source[k]) for k in keys]
    ids = []
    for stream in streams:
        size, frame = encode(owner, stream, ordered)
        restored = decode(owner, stream, size, frame)
        for (key, values), (token, fields) in zip(ordered, restored, strict=True):
            if token != identity(key) or any(
                v != fields[j] for j, v in enumerate(values) if "ior"[j] in stream
            ):
                raise ValueError(ERROR)
        hook("verified")
        ids.append(
            sql(
                "insert into bodies(decoded,stored,body) values(%s,%s,%b) returning id",
                (size, len(frame), frame),
            ).scalar_one()
        )
    output = ",output_messages=null" if layout == "F" else ""
    changed = sql(
        f"""update inference_calls set bid=%s,rid=%s,slot=t.n-1,input_messages=null,raw=null{output}
         from unnest(%s::text[]) with ordinality t(k,n) where inference_call_id=t.k and bid is null""",
        (ids[0], ids[-1], keys),
    ).rowcount
    if changed != len(keys):
        raise ValueError(ERROR)
    if (
        recent
        and sql("delete from recent where inference_call_id=any(%s)", (keys,)).rowcount
        != changed
    ):
        raise ValueError(ERROR)
    hook("located")
    return changed


def drain(engine, layout, target=4 * MIB, **options):
    total = 0
    while True:
        with engine.begin() as conn:
            n = batch(conn, layout, target, **options)
        if not n:
            return total
        total += n


def expression(layout, f, *, recent=False, batched=False):
    col = "inference_calls." + f
    if f == "output_messages" and layout != "F":
        return f"convert_to({col}::text,'UTF8')"
    block = "rid" if f == "raw" else "bid"
    fallback = ""
    if recent:
        fallback = f"""when inference_calls.bid is null then '\\x00'::bytea||
          convert_to((select r.{f} from recent r where r.inference_call_id=inference_calls.inference_call_id),'UTF8')"""
    ahead = ""
    if batched and f == "input_messages":
        ahead = f""",array_agg(inference_calls.bid) over
            (partition by inference_calls.org_id,inference_calls.session_id
            order by inference_calls.observed_at,inference_calls.inference_call_id
            rows between current row and {PAGE - 1} following)"""
    return f"""case when {col} is not null then '\\x00'::bytea||convert_to({col}::text,'UTF8')
        {fallback} else '\\x01'::bytea||convert_to(json_build_array(inference_calls.org_id,
        inference_calls.session_id,inference_calls.inference_call_id,inference_calls.{block},
        inference_calls.slot,{col}_bytes{ahead})::text,'UTF8') end"""


class Reader:
    """Two decoded frames per cursor, enough for adjacent H records."""

    def __init__(self, connection, layout, counts):
        self.connection = connection
        self.layout = layout
        self.counts = counts
        self.cache = {}
        self.pending = {}

    def page(self, tag, ahead):
        org, sid, stream, bid = tag
        if tag not in self.pending:
            ids = list(dict.fromkeys([bid] + [v for v in ahead if v is not None]))
            if len(ids) > PAGE or any(type(v) is not int for v in ids):
                raise ValueError(ERROR)
            self.pending.clear()
            # One 8 MiB compressed page, or the first frame alone if larger.
            result = self.connection.pgconn.exec_params(
                b"""with b as (
                    select id, decoded, stored, sum(stored) over(order by pos) as bytes,pos
                    from unnest($1::bigint[]) with ordinality u(id,pos) join bodies using(id)
                    where stored between 1 and 68157440 and decoded between 1 and 67108864)
                    select b.id,b.decoded,body from b join bodies using(id)
                    where bytes<=8388608 or pos=1""",
                [("{" + ",".join(map(str, ids)) + "}").encode()],
                result_format=1,
            )
            size = 0
            self.counts["queries"] += 1
            for i in range(result.ntuples):
                key = int.from_bytes(result.get_value(i, 0), "big")
                n = int.from_bytes(result.get_value(i, 1), "big")
                frame = result.get_value(i, 2)
                self.pending[org, sid, stream, key] = (n, frame)
                size += len(frame)
                self.counts.update(returned=len(frame) + 12, frames_fetched=1)
            self.counts["peak_page"] = max(self.counts["peak_page"], size)
            if tag not in self.pending:
                raise ValueError(ERROR)
        return self.pending.pop(tag)

    def field(self, f, item):
        if not item:
            raise ValueError(ERROR)
        if f == "output_messages" and self.layout != "F":
            return item
        if item[0] == 0:
            return item[1:]
        if item[0] != 1:
            raise ValueError(ERROR)
        org, sid, key, bid, slot, n, *ahead = json.loads(item[1:])
        stream = next(s for s in STREAMS[self.layout] if "ior"[FIELDS.index(f)] in s)
        tag = (org, sid, stream, bid)
        if tag not in self.cache:
            if len(self.cache) == 2:
                self.cache.pop(next(iter(self.cache)))
            # Server cursor row factories run under psycopg's connection lock.
            # FETCH has completed. Use the same backend and snapshot directly.
            if type(bid) is not int:
                raise ValueError(ERROR)
            if ahead:
                length, frame = self.page(tag, ahead[0])
            else:
                result = self.connection.pgconn.exec_params(
                    b"select decoded,stored,body from bodies where id=$1 and stored between 1 and 68157440 and decoded between 1 and 67108864",
                    [str(bid).encode()],
                    result_format=1,
                )
                if result.ntuples != 1:
                    raise ValueError(ERROR)
                row = (
                    *[int.from_bytes(result.get_value(0, i), "big") for i in (0, 1)],
                    result.get_value(0, 2),
                )
                if not row or len(row[2]) != row[1]:
                    raise ValueError(ERROR)
                length, _, frame = row
                self.counts.update(queries=1, returned=len(frame) + 8)
            rows = decode((org, sid), stream, length, frame)
            self.counts.update(
                blocks=1,
                decompressed=length,
                neighbors=len(rows) - 1,
            )
            self.cache[tag] = rows
        rows = self.cache[tag]
        if type(slot) is not int or not 0 <= slot < len(rows):
            raise ValueError(ERROR)
        token, values = rows[slot]
        value = values[FIELDS.index(f)]
        if token != identity(key) or len(value) != n:
            raise ValueError(ERROR)
        return value
