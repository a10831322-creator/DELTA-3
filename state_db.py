"""Estado en SQLite: posiciones, historial y ajustes se guardan en una sola transacción."""
import datetime as dt
import json
import logging
import os
import sqlite3

log = logging.getLogger("state_db")
HISTORY = 5000          # operaciones que se tienen en memoria (en disco se guardan todas)


def _today():
    return str(dt.datetime.now(dt.timezone.utc).date())


class State:
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, "bot.db")
        self.conn, self.warning = None, ""
        try:
            self._connect()
        except sqlite3.OperationalError:
            raise           # bloqueada, disco lleno...: NO es corrupción, no se toca el archivo
        except (sqlite3.DatabaseError, ValueError) as e:
            # Base dañada: se conserva una copia y se arranca en pausa (solo salidas).
            log.error("bot.db ilegible: %s", e)
            if self.conn is not None:
                self.conn.close()
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(self.path + suffix):
                    os.replace(self.path + suffix, self.path + ".corrupt" + suffix)
            self._connect()
            self.paused = True
            self.warning = "bot.db dañada (copia en bot.db.corrupt). Arranco EN PAUSA; revisa BingX y usa /reanudar."
            self.save()
        self._import_json(os.path.join(folder, "state.json"))

    def _connect(self):
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS positions (sym TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
        """)
        self.open = {s: json.loads(d) for s, d in self.conn.execute("SELECT sym, data FROM positions")}
        rows = self.conn.execute("SELECT data FROM trades ORDER BY id DESC LIMIT ?", (HISTORY,)).fetchall()
        self.closed = [json.loads(d) for (d,) in reversed(rows)]
        meta = dict(self.conn.execute("SELECT k, v FROM meta"))
        self.paused = json.loads(meta.get("paused", "false"))
        self.day = json.loads(meta.get("day", '["", 0]'))

    def _import_json(self, path):
        """Trae el state.json de la versión anterior. Solo una vez."""
        files = [p for p in (path, path + ".bak") if os.path.exists(p)]
        done = self.conn.execute("SELECT 1 FROM meta WHERE k='json_imported'").fetchone()
        if done or not files:
            return
        for p in files:
            try:
                with open(p, encoding="utf-8") as fh:
                    d = json.load(fh)
                opened, closed, paused = d["open"], d["closed"], d["paused"]
                break
            except (OSError, ValueError, KeyError, TypeError) as e:
                log.error("%s ilegible: %s", p, e)
        else:
            self.paused = True
            self.warning = "state.json dañado y sin copia válida. Arranco EN PAUSA; revisa BingX y usa /reanudar."
            self.save()
            return
        for trade in closed:
            self.add_closed(trade)
        self.open.update(opened)
        self.paused, self.day = paused, d.get("day", ["", 0])
        self.conn.execute("INSERT OR REPLACE INTO meta VALUES('json_imported', 'true')")
        self.save()                                  # todo en la misma transacción
        os.replace(p, path + ".migrated")
        log.info("state.json migrado: %d abiertas, %d cerradas", len(opened), len(closed))

    def add_closed(self, trade):
        """Se confirma en el siguiente save(), junto al borrado de la posición."""
        self.closed.append(trade)
        del self.closed[:-HISTORY]
        self.conn.execute("INSERT INTO trades(data) VALUES(?)", (json.dumps(trade),))

    def save(self):
        with self.conn:
            self.conn.execute("DELETE FROM positions")
            self.conn.executemany("INSERT INTO positions VALUES(?, ?)",
                                  [(s, json.dumps(p)) for s, p in self.open.items()])
            self.conn.executemany("INSERT OR REPLACE INTO meta VALUES(?, ?)",
                                  [("paused", json.dumps(self.paused)), ("day", json.dumps(self.day))])

    def signals_today(self):
        return self.day[1] if self.day[0] == _today() else 0

    def count_signal(self):
        self.day = [_today(), self.signals_today() + 1]

    def today_r(self, only_real=False):
        ini = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return sum(c["r"] for c in self.closed if c["ts"] >= ini and (c["real"] or not only_real))
