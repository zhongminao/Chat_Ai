"""Build and read the portable SQLite index of Skill Markdown."""

import argparse
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
from struct import Struct
from tempfile import NamedTemporaryFile

import httpx
import yaml

INDEX_NAME = "skill_index.sqlite3"
EMBED_URL = "http://127.0.0.1:8778/embed"
RERANK_URL = "http://127.0.0.1:8779/rerank"
VECTOR = Struct("<1024f")
INDEX_VERSION = 1
FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
MD_LINK = re.compile(r"(?<!!)\[[^\]\n]+\]\(([^)\s#]+\.md)(?:#[^)\s]*)?\)")
TERMS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[._-][a-z0-9]+)*")
CJK = re.compile(r"[\u3400-\u9fff]+")
CHUNK_CHARS = 750

SCHEMA = """
CREATE TABLE metadata (signature TEXT NOT NULL);
CREATE TABLE chunks (
    id INTEGER PRIMARY KEY,
    entry TEXT NOT NULL,
    path TEXT NOT NULL,
    heading TEXT NOT NULL,
    first_line INTEGER NOT NULL,
    last_line INTEGER NOT NULL,
    body TEXT NOT NULL,
    digest TEXT NOT NULL,
    vector BLOB NOT NULL
);
CREATE INDEX chunk_digest ON chunks(digest);
CREATE VIRTUAL TABLE keywords USING fts5(title, body, tokenize="unicode61 tokenchars '_'");
"""


@dataclass(frozen=True)
class Chunk:
    entry: str
    path: str
    heading: str
    first_line: int
    last_line: int
    body: str
    title: str


def terms(text):
    for token in TERMS.findall(text.casefold()):
        if CJK.fullmatch(token):
            if len(token) == 1:
                yield token
            else:
                yield from (token[i:i + 2] for i in range(len(token) - 1))
        else:
            parts = re.split(r"[._-]", token)
            yield "_".join(parts)
            if len(parts) > 1:
                yield from parts


def read_index(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def signature(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != INDEX_VERSION:
        raise ValueError("请使用当前版本重建 Skill 索引")
    return db.execute("SELECT signature FROM metadata").fetchone()[0]


def embeddings(client, url, texts):
    response = client.post(url, json={"texts": texts})
    response.raise_for_status()
    data = response.json()
    vectors = data["vectors"]
    if (len(vectors) != len(texts) or any(
        len(row) != VECTOR.size // 4 or not all(math.isfinite(value) for value in row)
        for row in vectors
    )):
        raise ValueError("无效的 BGE-M3 向量")
    model = data["signature"]
    if not isinstance(model, str) or not model:
        raise ValueError("缺少嵌入模型版本")
    return model, vectors


def markdown_chunks(root):
    entries = {p.parent: p for p in sorted(root.rglob("SKILL.md"))
               if p.is_file() and p.resolve() == p}
    pending = deque(entries.values())
    visited = set()
    while pending:
        path = pending.popleft()
        if path in visited:
            continue
        visited.add(path)
        entry = next((entries[p] for p in path.parents if p in entries), None)
        if entry is None:
            continue
        text = path.read_text(encoding="utf-8")
        front = FRONTMATTER.match(text)
        metadata = yaml.safe_load(front[1]) if front else {}
        display_name = metadata.get("description", "") if path == entry and isinstance(metadata, dict) else ""
        start = text[:front.end()].count("\n") if front else 0
        lines = text.splitlines()
        heading = path.stem if path != entry else entry.parent.name
        first = start + 1
        buffer = ""
        fence = ""
        for number, line in enumerate(lines[start:], start + 1):
            found = re.match(r"^ {0,3}([`~])\1{2,}", line)
            if not fence:
                title = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
                if title:
                    if buffer.strip():
                        yield Chunk(str(entry.relative_to(root)), str(path.relative_to(root)),
                                    heading, first, number - 1, buffer.strip(), str(display_name))
                    heading = title[1]
                    buffer = ""
                    first = number
                    continue
                for link in MD_LINK.findall(line):
                    target = (path.parent / link).resolve()
                    if target.is_relative_to(root) and target.is_file():
                        pending.append(target)
            if found and (not fence or found[1] == fence):
                fence = "" if fence else found[1]
            if buffer and len(buffer) + len(line) > CHUNK_CHARS:
                if buffer.strip():
                    yield Chunk(str(entry.relative_to(root)), str(path.relative_to(root)),
                                heading, first, number - 1, buffer.strip(), str(display_name))
                buffer = ""
                first = number
            while len(line) > CHUNK_CHARS:
                yield Chunk(str(entry.relative_to(root)), str(path.relative_to(root)),
                            heading, number, number, line[:CHUNK_CHARS], str(display_name))
                line = line[CHUNK_CHARS:]
                first = number
            buffer += line + "\n"
        if buffer.strip():
            yield Chunk(str(entry.relative_to(root)), str(path.relative_to(root)),
                        heading, first, len(lines), buffer.strip(), str(display_name))


def build(root, output, url, *, batch_size=4):
    if batch_size < 1:
        raise ValueError("batch_size 必须大于 0")
    # Replace the underlying database while preserving a shared index symlink.
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    fd = NamedTemporaryFile(prefix=".skill-index-", suffix=".sqlite3", dir=output.parent, delete=False)
    temporary = Path(fd.name)
    fd.close()
    try:
        with (closing(sqlite3.connect(temporary)) as db,
              httpx.Client(timeout=httpx.Timeout(30, connect=2), trust_env=False) as client):
            model, _ = embeddings(client, url, ["Skill"])
            vectors = {}
            if output.is_file():
                with closing(read_index(output)) as previous:
                    if previous.execute("PRAGMA user_version").fetchone()[0] == INDEX_VERSION and signature(previous) == model:
                        vectors = dict(previous.execute("SELECT digest, vector FROM chunks"))
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version = {INDEX_VERSION}")
            db.execute("INSERT INTO metadata VALUES (?)", (model,))
            chunks = iter(markdown_chunks(root.resolve()))
            count = 0
            paths = set()
            while batch := list(islice(chunks, batch_size)):
                texts = {
                    hashlib.sha256(text.encode()).hexdigest(): text
                    for row in batch
                    for text in (f"{row.path}\n{row.heading}\n{row.title}\n{row.body}",)
                }
                missing = {key: text for key, text in texts.items() if key not in vectors}
                if missing:
                    returned_model, result = embeddings(client, url, list(missing.values()))
                    if returned_model != model:
                        raise ValueError("索引期间嵌入模型版本改变")
                    vectors.update((key, VECTOR.pack(*values))
                                   for key, values in zip(missing, result, strict=True))
                for row in batch:
                    text = f"{row.path}\n{row.heading}\n{row.title}\n{row.body}"
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    db.execute("INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (count + 1, row.entry, row.path, row.heading, row.first_line,
                                row.last_line, row.body, digest, vectors[digest]))
                    db.execute("INSERT INTO keywords(rowid, title, body) VALUES (?, ?, ?)",
                               (count + 1, " ".join(terms(f"{row.path} {row.heading} {row.title}")),
                                " ".join(terms(row.body))))
                    count += 1
                    paths.add(row.path)
            if not count:
                raise ValueError("skills/ 中没有可索引的 Markdown")
            db.commit()
        os.replace(temporary, output)
        return len(paths), count
    finally:
        temporary.unlink(missing_ok=True)


def main():
    from ...agentsessionstate.config import PROJECT_ROOT, load

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills", type=Path, default=PROJECT_ROOT / "skills")
    parser.add_argument("--index", type=Path)
    parser.add_argument("--embed-url")
    parser.add_argument("--batch-size", type=int, default=4,
                        help="每次 embedding 请求的片段数，须与服务端上限匹配")
    args = parser.parse_args()
    config = load()
    output = args.index or config.storage_dir / INDEX_NAME
    documents, count = build(args.skills, output, args.embed_url or config.skill_search["embed_url"],
                             batch_size=args.batch_size)
    print(f"{output}: {documents} Markdown files, {count} chunks")


if __name__ == "__main__":
    main()
