"""Render WSGI endpoint and staff CLI for the GitHub Pages task."""
import argparse
import contextlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
from hashlib import sha256


@contextlib.contextmanager
def database():
    with contextlib.closing(sqlite3.connect(os.environ['STUDY_DB'], timeout=20)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS invitations (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, slot INTEGER,
                base TEXT, day2 INTEGER DEFAULT 0, rev INTEGER DEFAULT 0,
                last_digest TEXT
            );
            CREATE TABLE IF NOT EXISTS answers (
                id TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(id,seq)
            );
        """)
        with db:
            db.execute('BEGIN IMMEDIATE')
            yield db


def issue(pid, mode):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}',pid):
        raise ValueError('Invalid participant ID')
    code=secrets.token_urlsafe(24)
    with database() as db:
        db.execute('INSERT INTO invitations(id,digest) VALUES (?,?)',
                   (mode+'_'+pid,sha256(code.encode()).hexdigest()))
    return code


def handle(db, path, body, token, digest):
    pid=body.get('id')
    if not isinstance(pid,str):
        return '400 Bad Request',{}
    info=db.execute('SELECT digest,slot,base,day2,rev,last_digest FROM invitations WHERE id=?',(pid,)).fetchone()
    if not info or not hmac.compare_digest(info[0],sha256(token.encode()).hexdigest()):
        return '403 Forbidden',{}
    _,slot,base,day2,rev,last=info
    if path=='/api/open':
        if slot is None:
            scope=pid.split('_',1)[0]+'_'
            slot=db.execute('SELECT COUNT(*) FROM invitations WHERE substr(id,1,?)=? AND slot IS NOT NULL',(len(scope),scope)).fetchone()[0]%144
            db.execute('UPDATE invitations SET slot=? WHERE id=?',(slot,pid))
        state=json.loads(base) if base else None
        if state is not None:
            state['day2_started']=bool(day2)
            state['rows']=[json.loads(r[0]) for r in db.execute('SELECT payload FROM answers WHERE id=? ORDER BY seq',(pid,))]
        return '200 OK',dict(slot=slot,rev=rev,state=state)
    if body.get('rev')==rev-1 and last==digest:
        return '200 OK',dict(rev=rev)
    if body.get('rev')!=rev or slot is None:
        return '409 Conflict',{}
    if not base:
        state=body.get('initial')
        if not isinstance(state,dict) or state.get('id')!=pid or state.get('slot')!=slot or state.get('rows')!=[] or not isinstance(state.get('plan',{}).get('trials'),list):
            return '400 Bad Request',{}
        db.execute('UPDATE invitations SET base=? WHERE id=?',(json.dumps(state),pid))
    else:
        n=db.execute('SELECT COUNT(*) FROM answers WHERE id=?',(pid,)).fetchone()[0]
        plan=json.loads(base)['plan']['trials']
        if n>=len(plan):
            return '409 Conflict',{}
        expected=plan[n]
        row=body.get('row')
        if row is None:
            if not body.get('day2_started') or day2 or expected.get('phase')!='retention':
                return '409 Conflict',{}
            db.execute('UPDATE invitations SET day2=1 WHERE id=?',(pid,))
        else:
            if not isinstance(row,dict) or any(row.get(k)!=expected.get(k) for k in ('trial_index','stimulus_id','session','phase','correct_action')) or (expected.get('session')=='Day2' and not day2):
                return '409 Conflict',{}
            db.execute('INSERT INTO answers VALUES(?,?,?)',(pid,n+1,json.dumps(row)))
    db.execute('UPDATE invitations SET rev=rev+1,last_digest=? WHERE id=?',(digest,pid))
    return '200 OK',dict(rev=rev+1)


def app(env,start):
    headers=[('Content-Type','application/json'),('Cache-Control','no-store'),('Vary','Origin')]
    def reply(status,data):
        start(status,headers)
        return [json.dumps(data).encode()]
    path=env['PATH_INFO']
    if path=='/health' and env['REQUEST_METHOD']=='GET':
        return reply('200 OK',{'status':'ok'})
    if path not in ('/api/open','/api/save'):
        return reply('404 Not Found',{})
    origin=env.get('HTTP_ORIGIN')
    if not origin or origin!=os.environ.get('PAGES_ORIGIN'):
        return reply('403 Forbidden',{})
    headers.extend([('Access-Control-Allow-Origin',origin),('Access-Control-Allow-Methods','POST, OPTIONS'),('Access-Control-Allow-Headers','Content-Type, Authorization')])
    if env['REQUEST_METHOD']=='OPTIONS':
        start('204 No Content',headers)
        return []
    if env['REQUEST_METHOD']!='POST' or env.get('CONTENT_TYPE','').split(';')[0]!='application/json':
        return reply('400 Bad Request',{})
    try:
        size=int(env.get('CONTENT_LENGTH') or 0)
        if not 0<size<=4_000_000:
            return reply('413 Payload Too Large',{})
        raw=env['wsgi.input'].read(size)
        data=json.loads(raw)
        if not isinstance(data,dict):
            return reply('400 Bad Request',{})
    except (ValueError,TypeError):
        return reply('400 Bad Request',{})
    auth=env.get('HTTP_AUTHORIZATION','')
    if not auth.startswith('Bearer '):
        return reply('403 Forbidden',{})
    with database() as db:
        status,result=handle(db,path,data,auth[7:],sha256(raw).hexdigest())
    return reply(status,result)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('command',choices=['issue','export'])
    parser.add_argument('participant_id')
    parser.add_argument('--mode',choices=['study','rehearsal'],default='study')
    args=parser.parse_args()
    if args.command=='issue':
        print(issue(args.participant_id,args.mode))
    else:
        with database() as db:
            pid=args.mode+'_'+args.participant_id
            for record, in db.execute('SELECT payload FROM answers WHERE id=? ORDER BY seq',(pid,)):
                print(record)
