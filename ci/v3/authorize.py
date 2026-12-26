"""Alpha 的显式飞书授权申请。请求只进入队列；决定只能从收到的授权回复写入。"""
from __future__ import annotations
import argparse, hashlib, json, os, sqlite3, uuid
from datetime import datetime
from pathlib import Path

def db_path():
    val=os.environ.get("CI_AUTHORIZE_DB")
    if val: return Path(val)
    work=os.environ.get("ALPHA_WORK_DIR")
    if work: return Path(work).parent/"data"/"authorizations.db"
    return Path(__file__).with_name("authorizations.db")
DECISIONS = ("approved", "denied")

def now(): return datetime.now().astimezone().isoformat(timespec="seconds")
def conn():
    db_path().parent.mkdir(parents=True, exist_ok=True)
    c=sqlite3.connect(db_path(), timeout=15); c.row_factory=sqlite3.Row
    c.executescript('''CREATE TABLE IF NOT EXISTS requests(
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
      why TEXT NOT NULL, goal_id TEXT NOT NULL DEFAULT '', decision TEXT NOT NULL DEFAULT 'pending', reply TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL, decided_at TEXT NOT NULL DEFAULT '',
      outbox_id TEXT NOT NULL DEFAULT '', delivery TEXT NOT NULL DEFAULT 'queued');
      CREATE TABLE IF NOT EXISTS replies(
      message_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, decision TEXT NOT NULL,
      text TEXT NOT NULL, at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);''')
    cols={r[1] for r in c.execute('PRAGMA table_info(requests)')}
    if 'goal_id' not in cols:
        c.execute("ALTER TABLE requests ADD COLUMN goal_id TEXT NOT NULL DEFAULT ''")
    return c

def row(r): return dict(r) if r is not None else None

def proof_ok():
    """Only the Feishu bridge may record an owner decision."""
    proof=os.environ.get('CI_AUTHORIZE_BRIDGE_PROOF','')
    if not proof: return False
    c=conn(); r=c.execute("SELECT value FROM meta WHERE key='bridge_proof_hash'").fetchone()
    return bool(r and hashlib.sha256(proof.encode()).hexdigest()==r['value'])

def create(args):
    if not args.title.strip() or not args.body.strip(): raise ValueError("title and body are required")
    if not args.why.strip(): raise ValueError("why is required")
    c=conn(); rid='aq_'+uuid.uuid4().hex[:10]; ts=now()
    with c:
        c.execute('INSERT INTO requests(id,kind,title,body,why,goal_id,created_at) VALUES(?,?,?,?,?,?,?)', (rid,args.kind,args.title,args.body,args.why,getattr(args,'goal_id',''),ts))
    return row(c.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone())

def link(rid, oid, delivery):
    c=conn()
    with c: c.execute('UPDATE requests SET outbox_id=?,delivery=? WHERE id=?',(oid,delivery,rid))
    return row(c.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone())

def record(rid, decision, reply, message_id):
    if not proof_ok(): raise ValueError("owner authorization may only be recorded by the Feishu bridge")
    if decision not in DECISIONS: raise ValueError("decision must be approved or denied")
    if not reply.strip(): raise ValueError("reply must preserve the authorization instruction")
    if not message_id.strip(): raise ValueError("message_id is required")
    c=conn(); r=c.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
    if r is None: raise ValueError("unknown authorization request")
    # First valid answer stands; a transport retry is deduplicated. A second
    # message is returned as a new reply but cannot rewrite an existing decision.
    with c:
        inserted=c.execute('INSERT OR IGNORE INTO replies(message_id,request_id,decision,text,at) VALUES(?,?,?,?,?)',(message_id,rid,decision,reply,now())).rowcount
        if not inserted: return {"duplicate":True,"request":row(r)}
        # A new explicit owner message may revoke/revise. Transport retries are
        # deduplicated by message_id and cannot alter state.
        c.execute("UPDATE requests SET decision=?,reply=?,decided_at=? WHERE id=?",(decision,reply,now(),rid))
    return {"duplicate":False,"applied":True,"previous":r['decision'],"request":row(c.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone())}


import re
def parse_reply(text):
    """只接受标准回复 `授权 aq_xxx 同意|拒绝 理由`；不把普通同意误连到申请。"""
    m=re.match(r"^\s*(?:授权|authorize)\s+(aq_[a-z0-9]{8,16})\s+(同意|批准|不同意|拒绝|approve|approved|deny|denied)(?:[\s,，:：]+(.*))?$",text.strip(),re.I|re.S)
    if not m: return None
    d='approved' if m.group(2).lower() in ('同意','批准','approve','approved') else 'denied'
    return {'request_id':m.group(1),'decision':d,'reply':text.strip(),'reason':(m.group(3) or '').strip()}

def mirror(request):
    """Queue a uniquely numbered decision prompt using the existing delivery pipeline."""
    from ci.v3.outbox import Outbox
    rid=request['id']
    body=("【授权申请 "+rid+"】\n"+request['title']+"\n申请："+request['body']+"\n为什么需要："+request['why']
          +("\n相关目标："+request['goal_id'] if request.get('goal_id') else '')
        +"\n\n需要你的决定。请直接回复下面这一行（可把“同意”换成“拒绝”，在后面补充条件）：\n授权 "+rid+" 同意\n或\n授权 "+rid+" 拒绝")
    mailbox=os.environ.get('CI_MAILBOX_DB') or os.environ.get('ALPHA_MAILBOX_DB')
    if not mailbox: raise ValueError("Alpha mailbox database is not configured")
    m=Outbox(mailbox)
    o=m.enqueue(kind='resource_request',body=body,why_now='请求授权，非自动执行；你回复前 Alpha 不会视为获准。',urgency='urgent',dedup_key='authorization:'+rid)
    return o

def submit(request):
    """Queue a prompt and persist its delivery id. Does not grant permission."""
    if request is None: raise ValueError("unknown authorization request")
    o=mirror(request)
    return link(request['id'],o.get('id',''),str(o.get('status','')))

def open_request(args):
    r=create(args)
    try: return submit(r)
    except Exception as e:
        raise ValueError("request saved as "+r['id']+" but not submitted: "+str(e))

def respond(rid,decision,reply,message_id):
    rec=record(rid,decision,reply,message_id)
    return rec

def main(argv=None):
    p=argparse.ArgumentParser();sp=p.add_subparsers(dest='cmd',required=True)
    q=sp.add_parser('open'); q.add_argument('--kind',default='resource'); q.add_argument('--title',required=True);q.add_argument('--body',required=True);q.add_argument('--why',required=True);q.add_argument('--goal-id',default='')
    q=sp.add_parser('create'); q.add_argument('--kind',default='resource'); q.add_argument('--title',required=True);q.add_argument('--body',required=True);q.add_argument('--why',required=True);q.add_argument('--goal-id',default='')
    q=sp.add_parser('link');q.add_argument('--id',required=True);q.add_argument('--outbox-id',required=True);q.add_argument('--delivery',required=True)
    q=sp.add_parser('submit');q.add_argument('--id',required=True)
    q=sp.add_parser('record');q.add_argument('--id',required=True);q.add_argument('--decision',required=True,choices=DECISIONS);q.add_argument('--reply',required=True);q.add_argument('--message-id',required=True)
    q=sp.add_parser('get');q.add_argument('--id',required=True)
    q=sp.add_parser('list');q.add_argument('--limit',type=int,default=20);q.add_argument('--decision',default='')
    q=sp.add_parser('parse');q.add_argument('--text',required=True)
    a=p.parse_args(argv)
    try:
        if a.cmd=='open': out=open_request(a)
        elif a.cmd=='create': out=create(a)
        elif a.cmd=='link': out=link(a.id,a.outbox_id,a.delivery)
        elif a.cmd=='submit': out=submit(conn().execute('SELECT * FROM requests WHERE id=?',(a.id,)).fetchone())
        elif a.cmd=='record': out=record(a.id,a.decision,a.reply,a.message_id)
        elif a.cmd=='get': out=row(conn().execute('SELECT * FROM requests WHERE id=?',(a.id,)).fetchone())
        elif a.cmd=='parse': out=parse_reply(a.text)
        else:
            sql='SELECT * FROM requests'; ps=[]
            if a.decision: sql+=' WHERE decision=?';ps.append(a.decision)
            sql+=' ORDER BY created_at DESC LIMIT ?';ps.append(a.limit)
            out=[row(r) for r in conn().execute(sql,ps)]
        print(json.dumps({'ok':True,'data':out},ensure_ascii=False));return 0
    except (ValueError,sqlite3.Error) as e:
        print(json.dumps({'ok':False,'error':str(e)},ensure_ascii=False));return 1
if __name__=='__main__': raise SystemExit(main())
