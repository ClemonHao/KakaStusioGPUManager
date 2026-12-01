"""Node-local durable command journal and reliable event outbox."""
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid
from contextlib import contextmanager

from app.storage import canonical_json


class Journal:
    def __init__(self,path:Path):
        path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.path=path
        with self.db() as c:
            c.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY,digest TEXT NOT NULL,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS executions(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,payload TEXT NOT NULL,
                state TEXT NOT NULL,prompt_id TEXT,cancel INTEGER NOT NULL DEFAULT 0,result TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,payload TEXT NOT NULL,created REAL NOT NULL);
            ''')
            if not c.execute("SELECT 1 FROM metadata WHERE key='node_id'").fetchone():
                c.execute('INSERT INTO metadata VALUES (?,?)',('node_id',json.dumps(str(uuid.uuid4()))))
        path.chmod(0o600)

    @contextmanager
    def db(self):
        connection=sqlite3.connect(self.path,timeout=15)
        connection.row_factory=sqlite3.Row
        connection.execute('BEGIN IMMEDIATE')
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get(self,key,default=None):
        with self.db() as c:
            row=c.execute('SELECT value FROM metadata WHERE key=?',(key,)).fetchone()
            return json.loads(row['value']) if row else default

    def put(self,key,value):
        with self.db() as c:
            c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(key,json.dumps(value)))

    def command(self,command_id,payload):
        digest=hashlib.sha256(canonical_json(payload)).hexdigest()
        with self.db() as c:
            old=c.execute('SELECT digest FROM commands WHERE id=?',(command_id,)).fetchone()
            if old and old['digest']!=digest:
                raise ValueError('Command ID reused with different content')
            c.execute('INSERT OR IGNORE INTO commands VALUES (?,?,?)',(command_id,digest,json.dumps(payload)))
        return old is None

    @staticmethod
    def execution_id(payload):
        return payload['task_id']+':'+str(payload['allocation_version'])

    def accept(self,payload):
        execution_id=self.execution_id(payload)
        with self.db() as c:
            c.execute('INSERT OR IGNORE INTO executions(id,task_id,payload,state) VALUES (?,?,?,?)',
                (execution_id,payload['task_id'],json.dumps(payload),'received'))
        return execution_id

    def execution(self,execution_id):
        with self.db() as c:
            row=c.execute('SELECT * FROM executions WHERE id=?',(execution_id,)).fetchone()
            if not row:return None
            return {**dict(row),'payload':json.loads(row['payload']),'result':json.loads(row['result'])}

    def unfinished(self):
        with self.db() as c:
            return [r['id'] for r in c.execute("SELECT id FROM executions WHERE state NOT IN ('succeeded','failed','cancelled','rejected')")]

    def update(self,execution_id,**values):
        if not values:return
        if not set(values)<= {'state','prompt_id','cancel','result'}:raise ValueError('Invalid journal field')
        if 'result' in values:values['result']=json.dumps(values['result'])
        with self.db() as c:
            c.execute('UPDATE executions SET '+','.join(k+'=?' for k in values)+' WHERE id=?',(*values.values(),execution_id))

    def event(self,execution_id,state,**extras):
        row=self.execution(execution_id)
        p=row['payload']
        event={'event_id':str(uuid.uuid4()),'task_id':p['task_id'],'allocation_version':p['allocation_version'],
               'gpu_uuid':p['gpu_uuid'],'command_id':p.get('command_id'),'state':state,**extras}
        with self.db() as c:
            c.execute('UPDATE executions SET state=? WHERE id=?',(state,execution_id))
            c.execute('INSERT INTO outbox VALUES (?,?,?)',(event['event_id'],json.dumps(event),time.time()))
        return event

    def pending(self):
        with self.db() as c:
            return [json.loads(r['payload']) for r in c.execute('SELECT payload FROM outbox ORDER BY created LIMIT 100')]

    def acknowledge(self,event_id):
        with self.db() as c:
            c.execute('DELETE FROM outbox WHERE id=?',(event_id,))
