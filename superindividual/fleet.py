"""Fixed Fleet routing. Storage handles and routing vectors stay inside the Harness."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from random import random
import sqlite3
from time import time

from .embedding import unit
from .node import journal_records


class Fleet:
    def __init__(self, path, nodes, encode, *, capacity=4096, max_hops=4, draw=random):
        self.path = path
        self.nodes = {str(node.path): node for node in nodes}
        self.encode = encode
        self.capacity = capacity
        self.max_hops = max_hops
        self.draw = draw
        if not self.nodes or any(n.version < 3 for n in self.nodes.values()) or capacity < 1 or not 1 <= max_hops <= 4:
            raise ValueError("Invalid Fleet configuration")
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS keys (
                    handle TEXT PRIMARY KEY, vector TEXT NOT NULL, weight REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS roots (
                    path TEXT PRIMARY KEY, user INTEGER NOT NULL, session INTEGER NOT NULL,
                    entry TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(user, session));
                CREATE TABLE IF NOT EXISTS user_routing (
                    user INTEGER PRIMARY KEY, profile TEXT NOT NULL, entry TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS branches (
                    path TEXT PRIMARY KEY, parent_path TEXT NOT NULL, sender TEXT NOT NULL,
                    recipient TEXT NOT NULL, rewarded INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS relay (
                    id INTEGER PRIMARY KEY, source TEXT NOT NULL, batch INTEGER NOT NULL,
                    position INTEGER NOT NULL, path TEXT, target TEXT, content TEXT NOT NULL,
                    at REAL NOT NULL, shared INTEGER NOT NULL DEFAULT 1,
                    error TEXT, delivered INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(source, batch, position));
            """)
        for node in self.nodes.values():
            node.peer_enabled = len(self.nodes) > 1

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def seed(self, node, text):
        vector = unit(self.encode(text))
        with self.transaction() as db:
            db.execute("INSERT INTO keys(handle, vector) VALUES (?, ?) ON CONFLICT DO NOTHING",
                       (str(node.path), json.dumps(vector)))

    def candidates(self, db, vector, exclude=()):
        rows = [row for row in db.execute("SELECT * FROM keys")
                if row["handle"] in self.nodes and row["handle"] not in exclude]
        return sorted(rows, key=lambda row: (
            -sum(a * b for a, b in zip(vector, json.loads(row["vector"]), strict=True)), row["handle"]))

    def hit(self, db, target, vector):
        row = db.execute("SELECT vector FROM keys WHERE handle = ?", (target,)).fetchone()
        previous = json.loads(row["vector"])
        moved = unit([.99 * a + .01 * b for a, b in zip(previous, vector, strict=True)])
        db.execute("UPDATE keys SET vector = ? WHERE handle = ?", (json.dumps(moved), target))

    def make_room(self, db):
        count = db.execute("SELECT COUNT(*) FROM roots WHERE state != 'archived'").fetchone()[0]
        if count < self.capacity:
            return
        old = db.execute("SELECT path FROM roots WHERE state = 'closed' ORDER BY rowid LIMIT 1").fetchone()
        if old is None:
            raise ValueError("Routing ring is full of active conversations")
        db.execute("UPDATE roots SET state = 'archived' WHERE path = ?", (old["path"],))

    def send(self, user, content, *, session=None, profile=None, shared=False, at=None):
        """Open using a profile or continue using an existing binding."""
        if (type(user) is not int or not 0 <= user < 10**18 or not content.strip()
                or session is not None and (type(session) is not int or not 0 <= session < 10**18)):
            raise ValueError("Invalid user or empty message")
        at = time() if at is None else at
        with self.transaction() as db:
            if session is None:
                self.make_room(db)
                saved = db.execute("SELECT profile, entry FROM user_routing WHERE user = ?", (user,)).fetchone()
                fingerprint = sha256(profile.encode()).hexdigest() if profile is not None else None
                if saved and saved["entry"] in self.nodes and fingerprint in (None, saved["profile"]):
                    entry = saved["entry"]
                else:
                    if profile is None:
                        raise ValueError("A profile is required to choose a Fleet entry")
                    targets = self.candidates(db, unit(self.encode(profile)))
                    if not targets:
                        raise ValueError("No available entry")
                    entry = targets[0]["handle"]
                    db.execute("INSERT INTO user_routing VALUES (?,?,?) ON CONFLICT(user) DO UPDATE "
                               "SET profile=excluded.profile, entry=excluded.entry", (user, fingerprint, entry))
                session = db.execute("SELECT COALESCE(MAX(session), -1) + 1 FROM roots WHERE user = ?",
                                     (user,)).fetchone()[0]
                path = f"{user}.{session}"
                db.execute("INSERT INTO roots VALUES (?, ?, ?, ?, 'active')", (path, user, session, entry))
            else:
                path = f"{user}.{session}"
                root = db.execute("SELECT * FROM roots WHERE path = ?", (path,)).fetchone()
                if root is None or root["entry"] not in self.nodes:
                    raise ValueError("Unknown entry binding")
                if root["state"] == "archived":
                    self.make_room(db)
                entry = root["entry"]
                db.execute("UPDATE roots SET state = 'active' WHERE path = ?", (path,))
            index = db.execute("SELECT COALESCE(MAX(batch), -1) + 1 FROM relay WHERE source = ''").fetchone()[0]
            db.execute("INSERT INTO relay(source,batch,position,path,target,content,at,shared) VALUES ('',?,0,?,?,?,?,?)",
                       (index, path, entry, content, at, shared))
        self.deliver("")
        return path

    def close(self, path):
        with self.transaction() as db:
            root = db.execute("SELECT state FROM roots WHERE path = ?", (path,)).fetchone()
            if root is None:
                raise ValueError("Unknown conversation")
            if root["state"] != "active":
                return
            unfinished = db.execute("SELECT 1 FROM relay WHERE (path = ? OR path LIKE ?) "
                                    "AND target IS NOT NULL AND delivered = 0", (path, path + ".%")).fetchone()
            if unfinished:
                raise ValueError("Conversation has pending relays")
            if any(row["path"] == path or row["path"].startswith(path + ".")
                   for node in self.nodes.values() for row in node.state().pending.values()):
                raise ValueError("Conversation still has queued inputs")
            rewarded = db.execute("SELECT path, recipient FROM branches WHERE path LIKE ? AND rewarded = 0",
                                  (path + ".%",)).fetchall()
            for branch in rewarded:
                depth = branch["path"].count(".") - 1
                db.execute("UPDATE keys SET weight = weight + ? WHERE handle = ?",
                           (.02 * depth / self.max_hops, branch["recipient"]))
                db.execute("UPDATE branches SET rewarded = 1 WHERE path = ?", (branch["path"],))
            db.execute("UPDATE roots SET state = 'closed' WHERE path = ? AND state = 'active'", (path,))

    def destination(self, db, source, path, opening, content, scope):
        parts = path.split(".")
        root = db.execute("SELECT * FROM roots WHERE path = ?", (".".join(parts[:2]),)).fetchone()
        if scope != "shared" or not root or root["state"] != "active":
            raise ValueError("Path unavailable in this view")
        edge = db.execute("SELECT * FROM branches WHERE path = ?", (path,)).fetchone()
        if not opening:
            if edge and source in (edge["sender"], edge["recipient"]):
                return path, edge["recipient"] if source == edge["sender"] else edge["sender"]
            raise ValueError("Sender is not a participant on this branch")
        terminal = edge["recipient"] if edge else root["entry"] if len(parts) == 2 else None
        if terminal != source or len(parts) - 2 >= self.max_hops:
            raise ValueError("Only the bound terminal can open a child within the hop budget")
        ancestors = {root["entry"]}
        for i in range(3, len(parts) + 1):
            ancestor = db.execute("SELECT recipient FROM branches WHERE path = ?", (".".join(parts[:i]),)).fetchone()
            ancestors.add(ancestor["recipient"])
        targets = self.candidates(db, unit(self.encode(content)), ancestors)
        if not targets:
            raise ValueError("No eligible peer")
        chosen = targets[0]
        weight = db.execute("SELECT weight FROM keys WHERE handle = ?", (source,)).fetchone()[0]
        difference = chosen["weight"] - weight
        probability = 1 / (1 + 9 ** max(-100, min(100, -difference)))
        if self.draw() >= probability:
            raise ValueError("Peer declined by the weight gate")
        child = db.execute("SELECT COUNT(*) FROM branches WHERE parent_path = ?", (path,)).fetchone()[0]
        branch = f"{path}.{child}"
        db.execute("INSERT INTO branches(path,parent_path,sender,recipient) VALUES (?, ?, ?, ?)",
                   (branch, path, source, chosen["handle"]))
        return branch, chosen["handle"]

    def flush(self, node):
        """Replay committed route intents, then hand off each staged relay once."""
        source = str(node.path)
        with node.journal.open() as file:
            file.seek(0)
            commits = [(i, row) for i, row in enumerate(journal_records(file, {"commit"})) if row.get("routes")]
        with self.transaction() as db:
            for batch, row in commits:
                for position, route in enumerate(row["routes"]):
                    if db.execute("SELECT 1 FROM relay WHERE source = ? AND batch = ? AND position = ?",
                                  (source, batch, position)).fetchone():
                        continue
                    path = target = error = None
                    try:
                        path, target = self.destination(db, source, route["path"], route["new"],
                                                        route["content"], row["scope"])
                    except ValueError as failure:
                        error = str(failure)
                    db.execute("INSERT INTO relay(source,batch,position,path,target,content,at,error) "
                               "VALUES (?,?,?,?,?,?,?,?)", (source, batch, position, path, target, route["content"],
                                                            row["at"] + row["duration"], error))
        return self.deliver(source)

    def deliver(self, source):
        outcomes = []
        with self.transaction() as db:
            pending = db.execute("SELECT * FROM relay WHERE source = ? AND delivered = 0 ORDER BY id", (source,)).fetchall()
            for row in pending:
                if not row["error"]:
                    target = self.nodes[row["target"]]
                    latest = next(reversed(target.state().arrivals.values()), None)
                    at = max(row["at"], latest["at"]) if latest else row["at"]
                    if row["shared"]:
                        self.hit(db, row["target"], unit(self.encode(row["content"])))
                    target.enqueue(int(row["path"].split(".")[0]), row["content"], shared=bool(row["shared"]), at=at,
                                   occurred_at=row["at"], fleet_path=row["path"], relay=f"{self.path}:{row['id']}")
                db.execute("UPDATE relay SET delivered = 1 WHERE id = ?", (row["id"],))
                outcomes.append({"path": row["path"], "error": row["error"]})
        return outcomes

    def step(self, node, model, *, now=None):
        self.deliver("")
        self.flush(node)
        result = node.step(model, now=time() if now is None else now)
        if result:
            result["fleet"] = self.flush(node)
        return result
